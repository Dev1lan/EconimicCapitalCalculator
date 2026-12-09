#include "cfcore/columnar_io.hpp"

#include <array>
#include <algorithm>
#include <cstdio>
#include <filesystem>
#include <stdexcept>
#include "cfcore/finance.hpp"
#include "cfcore/task_pool.hpp"
#include "internal/deal_parse.hpp"

#ifdef CFCORE_WITH_ARROW
#include <arrow/api.h>
#include <arrow/io/api.h>
#include <arrow/ipc/api.h>
#include <arrow/util/thread_pool.h>
#include <parquet/arrow/reader.h>
#include <parquet/arrow/writer.h>
#include <parquet/properties.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#endif

namespace cfcore {
#ifdef CFCORE_WITH_ARROW
namespace {
using namespace detail;
constexpr int64_t kInputBatch = 16384;
constexpr int64_t kOutputBatch = 65536;
constexpr int64_t kRowGroup = 262144;

// stdin is a pipe, not a random-access file. Track the logical position without
// lseek (ReadableFile is allowed to seek when reading IPC message padding).
class PipeInputStream final : public arrow::io::InputStream {
public:
    arrow::Status Close() override { closed_ = true; return arrow::Status::OK(); }
    bool closed() const override { return closed_; }
    arrow::Result<int64_t> Tell() const override { return position_; }
    arrow::Result<int64_t> Read(int64_t count, void* output) override {
        if (closed_) return arrow::Status::Invalid("Arrow stdin stream is closed");
        if (count < 0) return arrow::Status::Invalid("negative read size");
        const auto read = std::fread(output, 1, static_cast<size_t>(count), stdin);
        if (std::ferror(stdin)) return arrow::Status::IOError("failed reading Arrow IPC from stdin");
        position_ += read;
        return static_cast<int64_t>(read);
    }
    arrow::Result<std::shared_ptr<arrow::Buffer>> Read(int64_t count) override {
        ARROW_ASSIGN_OR_RAISE(auto buffer, arrow::AllocateResizableBuffer(count));
        ARROW_ASSIGN_OR_RAISE(auto read, Read(count, buffer->mutable_data()));
        ARROW_RETURN_NOT_OK(buffer->Resize(read, false));
        return std::shared_ptr<arrow::Buffer>(std::move(buffer));
    }
private:
    int64_t position_ = 0;
    bool closed_ = false;
};

// The writer coordinator calls Arrow from outside the worker pool. Column
// encoding tasks use the same FIFO as calculation/prefetch, with no global pool.
class SharedArrowExecutor final : public arrow::internal::Executor {
public:
    explicit SharedArrowExecutor(TaskPool& pool) : pool_(pool) {}
    int GetCapacity() override { return static_cast<int>(pool_.size()); }
    bool OwnsThisThread() override { return pool_.owns_this_thread(); }
    arrow::Status SpawnReal(arrow::internal::TaskHints, arrow::internal::FnOnce<void()> task,
                            arrow::StopToken token, StopCallback&& stopped) override {
        try {
            (void)pool_.submit([task = std::move(task), token = std::move(token), stopped = std::move(stopped)]() mutable {
                const auto status = token.Poll();
                if (!status.ok()) {
                    if (stopped) std::move(stopped)(status);
                } else {
                    std::move(task)();
                }
            });
            return arrow::Status::OK();
        } catch (const std::bad_alloc&) {
            return arrow::Status::OutOfMemory("cannot enqueue Parquet column task");
        } catch (const std::exception& error) {
            return arrow::Status::Invalid(error.what());
        }
    }
private:
    TaskPool& pool_;
};

void checked(const arrow::Status& status) {
    if (!status.ok()) throw std::runtime_error(status.ToString());
}
template <class T> T checked(arrow::Result<T> result) {
    if (!result.ok()) throw std::runtime_error(result.status().ToString());
    return std::move(result).ValueOrDie();
}
std::filesystem::path utf8_path(const std::string& path) {
    return std::filesystem::path(std::u8string(path.begin(), path.end()));
}
std::shared_ptr<arrow::DataType> field_type(Field f) {
    if (f == Field::deal_id) return arrow::int64();
    if (f == Field::portfolio_key || f == Field::interest_payment_rule_day_num ||
        f == Field::regular_payment_rule_day_num || f == Field::repricing_rule_day_num ||
        f == Field::indicator_lag_days) return arrow::int32();
    if (f == Field::current_principal_amt || (f >= Field::interest_rate && f <= Field::accrued_interest))
        return arrow::float64();
    if (f == Field::report_dttm || f == Field::deal_dttm || f == Field::maturity_dttm ||
        f == Field::interest_payment_rule_start_dttm || f == Field::regular_payment_rule_start_dttm ||
        f == Field::repricing_rule_start_dttm) return arrow::date32();
    return arrow::utf8();
}
}  // namespace

bool columnar_available() { return true; }

struct ColumnarDealReader::Impl {
    // Keep the file reader alive for as long as its batch reader.
    std::shared_ptr<arrow::io::InputStream> input;
    std::unique_ptr<parquet::arrow::FileReader> parquet_reader;
    std::shared_ptr<arrow::ipc::RecordBatchFileReader> ipc_file;
    std::shared_ptr<arrow::RecordBatchReader> reader;
    std::shared_ptr<arrow::RecordBatch> batch;
    std::array<int, static_cast<size_t>(Field::count)> indices;
    int file_batch = 0;
    int64_t row = 0;
    bool finished = false;

    Impl(const std::string& path, const std::string& format) {
        std::shared_ptr<arrow::Schema> schema;
        auto ipc_options = arrow::ipc::IpcReadOptions::Defaults();
        ipc_options.use_threads = false;
        if (format == "parquet") {
            auto file = checked(arrow::io::ReadableFile::Open(path));
            parquet_reader = checked(parquet::arrow::OpenFile(file, arrow::default_memory_pool()));
            parquet_reader->set_batch_size(kInputBatch);
            parquet_reader->set_use_threads(false);  // Prefetch already uses the shared calculation pool.
            checked(parquet_reader->GetSchema(&schema));
            reader = checked(parquet_reader->GetRecordBatchReader());
        } else if (format == "arrow") {
            auto file = checked(arrow::io::MemoryMappedFile::Open(path, arrow::io::FileMode::READ));
            ipc_file = checked(arrow::ipc::RecordBatchFileReader::Open(file, ipc_options));
            schema = ipc_file->schema();
        } else if (format == "arrow-stream") {
            if (path == "-") {
#ifdef _WIN32
                _setmode(_fileno(stdin), _O_BINARY);
#endif
                input = std::make_shared<PipeInputStream>();
            } else {
                input = checked(arrow::io::ReadableFile::Open(path));
            }
            reader = checked(arrow::ipc::RecordBatchStreamReader::Open(input, ipc_options));
            schema = reader->schema();
        } else {
            throw std::runtime_error("unknown columnar input format: " + format);
        }
        std::map<std::string, bool> names;
        for (const auto& field : schema->fields()) {
            if (!names.emplace(field->name(), true).second)
                throw std::runtime_error("duplicate input column: " + field->name());
        }
        size_t ordinal = 0;
        for (const auto& fields : {std::span<const char* const>(kRequiredColumns),
                                   std::span<const char* const>(kOptionalColumns)}) {
            for (const char* name : fields) {
                const int index = schema->GetFieldIndex(name);
                indices[ordinal] = index;
                if (index < 0 && ordinal < std::size(kRequiredColumns))
                    throw std::runtime_error("missing input column: " + std::string(name));
                if (index >= 0 && !schema->field(index)->type()->Equals(field_type(static_cast<Field>(ordinal))))
                    throw std::runtime_error("wrong Arrow type for column: " + std::string(name));
                ++ordinal;
            }
        }
    }

    bool next_row() {
        if (finished) return false;
        while (!batch || row == batch->num_rows()) {
            row = 0;
            if (reader) {
                checked(reader->ReadNext(&batch));
            } else {
                if (file_batch == ipc_file->num_record_batches()) {
                    batch.reset();
                    finished = true;
                    return false;
                }
                batch = checked(ipc_file->ReadRecordBatch(file_batch++));
            }
            if (!batch) {
                finished = true;
                return false;
            }
        }
        return true;
    }

    const arrow::Array* cell(Field field) const {
        const int index = indices[static_cast<size_t>(field)];
        if (index < 0 || batch->column(index)->IsNull(row)) return nullptr;
        return batch->column(index).get();
    }
    std::string text(Field field) const {
        const auto* value = cell(field);
        return value ? static_cast<const arrow::StringArray*>(value)->GetString(row) : std::string{};
    }
    int64_t integer(Field field) const {
        const auto* value = cell(field);
        if (!value) throw RowError{};
        if (field == Field::deal_id) return static_cast<const arrow::Int64Array*>(value)->Value(row);
        return static_cast<const arrow::Int32Array*>(value)->Value(row);
    }
    double number(Field field) const {
        const auto* value = cell(field);
        if (!value) throw RowError{};
        return static_cast<const arrow::DoubleArray*>(value)->Value(row);
    }
    std::optional<double> optional_number(Field field) const {
        return cell(field) ? std::optional<double>(number(field)) : std::nullopt;
    }
    Date date(Field field) const {
        const auto* value = cell(field);
        if (!value) throw RowError{};
        return static_cast<const arrow::Date32Array*>(value)->Value(row);
    }
    PaymentRule rule(Field start, Field period, Field day, Date default_start) const {
        const auto period_text = text(period);
        if (period_text.empty()) return {};
        auto result = parse_rule("", period_text, "", cell(start) ? date(start) : default_start);
        result.day = cell(day) ? static_cast<int32_t>(integer(day)) : 0;
        return result;
    }

    void decode(std::vector<Deal>& deals, DealArena& arena, std::vector<DealError>& errors) {
        Deal d;
        d.instrument_id = cell(Field::deal_id) ? integer(Field::deal_id) : 0;
        const auto interest = arena.interest_dates.size();
        const auto principal = arena.principal_items.size();
        const auto resets = arena.reset_items.size();
        try {
            if (text(Field::currency_id) != "RUB") {
                errors.push_back({d.instrument_id, ErrorCode::Unsupported});
                return;
            }
            d.instrument_id = integer(Field::deal_id);
            d.portfolio_key = static_cast<int32_t>(integer(Field::portfolio_key));
            d.side = parse_side(text(Field::side));
            d.outstanding_principal = number(Field::current_principal_amt);
            d.report_date = date(Field::report_dttm);
            d.start_date = date(Field::deal_dttm);
            d.maturity_date = date(Field::maturity_dttm);
            d.amortization = parse_amortization(text(Field::discriminator));
            d.rate_type = parse_rate_type(text(Field::rate_type_cd));
            d.day_count = parse_day_count(text(Field::day_convention_cd));
            d.rate = number(Field::interest_rate);
            d.indicator_rate = optional_number(Field::base_indicator_rate);
            d.cap = optional_number(Field::cap_limit_interest_rate);
            d.floor = optional_number(Field::floor_limit_interest_rate);
            d.accrued_interest = optional_number(Field::accrued_interest);
            d.interest_rule = rule(Field::interest_payment_rule_start_dttm, Field::interest_payment_rule_period_cd,
                                   Field::interest_payment_rule_day_num, d.start_date);
            d.principal_rule = rule(Field::regular_payment_rule_start_dttm, Field::regular_payment_rule_period_cd,
                                    Field::regular_payment_rule_day_num, d.start_date);
            d.reset_rule = rule(Field::repricing_rule_start_dttm, Field::repricing_rule_period_cd,
                                Field::repricing_rule_day_num, d.start_date);
            if (cell(Field::indicator_lag_days)) {
                const auto days = integer(Field::indicator_lag_days);
                if (days < 0) {
                    errors.push_back({d.instrument_id, ErrorCode::InvalidIndicatorLag});
                    return;
                }
                d.indicator_lag_days = static_cast<int32_t>(days);
            }
            d.unsupported_indicator_lag = !text(Field::indicator_lag_cd).empty();
            d.interest_schedule = parse_dates(text(Field::interest_payment), arena.interest_dates);
            d.principal_schedule = parse_principal(text(Field::principal_payment), arena.principal_items);
            d.reset_schedule = parse_resets(text(Field::repricing_dttm_schedule),
                                           text(Field::repricing_dttm_rate_schedule_fixed), arena.reset_items);
            d.final_rate_schedule = parse_resets("", text(Field::repricing_final_rate_schedule), arena.reset_items);
            deals.push_back(d);
        } catch (const RowError&) {
            arena.interest_dates.resize(interest);
            arena.principal_items.resize(principal);
            arena.reset_items.resize(resets);
            errors.push_back({d.instrument_id, ErrorCode::ParseError});
        }
    }
};

ColumnarDealReader::ColumnarDealReader(const std::string& path, const std::string& format)
    : impl_(std::make_unique<Impl>(path, format)) {}
ColumnarDealReader::~ColumnarDealReader() = default;
bool ColumnarDealReader::next_batch(size_t count, std::vector<Deal>& deals, DealArena& arena,
                                   std::vector<DealError>& errors) {
    if (!count) throw std::invalid_argument("batch size must be positive");
    deals.clear();
    arena.interest_dates.clear();
    arena.principal_items.clear();
    arena.reset_items.clear();
    bool any = false;
    while (deals.size() < count && impl_->next_row()) {
        any = true;
        impl_->decode(deals, arena, errors);
        ++impl_->row;
    }
    return any;
}

struct ColumnarFlowWriter::Impl {
    std::string target, temporary;
    bool rounding = false, closed = false;
    std::shared_ptr<arrow::Schema> schema;
    std::shared_ptr<arrow::Array> dictionary;
    std::shared_ptr<arrow::io::FileOutputStream> output;
    std::unique_ptr<SharedArrowExecutor> executor;
    std::unique_ptr<parquet::arrow::FileWriter> parquet_writer;
    std::shared_ptr<arrow::ipc::RecordBatchWriter> ipc_writer;

    ~Impl() {
        // Never publish a footer written by destructor cleanup after a failed run.
        parquet_writer.reset();
        ipc_writer.reset();
        output.reset();
        if (!closed && !temporary.empty()) {
            std::error_code ignored;
            std::filesystem::remove(utf8_path(temporary), ignored);
        }
    }

    void open(const std::string& path, const std::string& format, const std::string& compression, bool round, TaskPool* pool) {
        target = path;
        temporary = path + ".partial";
        rounding = round;
        schema = arrow::schema({
            arrow::field("instrument_id", arrow::int64(), false),
            arrow::field("payment_date", arrow::date32(), false),
            arrow::field("cash_flow_type", arrow::dictionary(arrow::int8(), arrow::utf8()), false),
            arrow::field("amount", arrow::float64(), false),
            arrow::field("rate_used", arrow::float64(), false),
            arrow::field("year_fraction", arrow::float64(), false)},
            arrow::key_value_metadata({"cfcore.schema", "cfcore.money_rounding"},
                                     {"cashflows-v1", round ? "cents" : "none"}));
        arrow::StringBuilder labels;
        checked(labels.Append("PRINCIPAL"));
        checked(labels.Append("INTEREST"));
        dictionary = checked(labels.Finish());
        output = checked(arrow::io::FileOutputStream::Open(temporary));
        if (format == "parquet") {
            parquet::WriterProperties::Builder properties;
            properties.max_row_group_length(kRowGroup);
            // Amounts have high cardinality: avoid repeatedly building a large
            // dictionary only to fall back. Byte-stream split preserves float64
            // bits while making the exponent/mantissa byte streams compressible.
            properties.disable_dictionary("amount")->encoding("amount", parquet::Encoding::BYTE_STREAM_SPLIT);
            if (compression == "zstd") properties.compression(arrow::Compression::ZSTD)->compression_level(1);
            else if (compression == "snappy") properties.compression(arrow::Compression::SNAPPY);
            else if (compression == "none") properties.compression(arrow::Compression::UNCOMPRESSED);
            else throw std::runtime_error("unknown parquet compression: " + compression);
            parquet::ArrowWriterProperties::Builder arrow_properties;
            arrow_properties.store_schema();
            if (pool && pool->size() > 1) {
                executor = std::make_unique<SharedArrowExecutor>(*pool);
                arrow_properties.set_use_threads(true)->set_executor(executor.get());
            } else {
                arrow_properties.set_use_threads(false);
            }
            parquet_writer = checked(parquet::arrow::FileWriter::Open(
                *schema, arrow::default_memory_pool(), output, properties.build(), arrow_properties.build()));
        } else if (format == "arrow") {
            auto options = arrow::ipc::IpcWriteOptions::Defaults();
            options.use_threads = false;
            ipc_writer = checked(arrow::ipc::MakeFileWriter(output, schema, options));
        } else throw std::runtime_error("unknown columnar output format: " + format);
    }

    void write(std::span<const CashFlow> flows) {
        if (closed) throw std::runtime_error("cashflow writer is closed");
        while (!flows.empty()) {
            auto slice = flows.first(std::min<size_t>(kOutputBatch, flows.size()));
            flows = flows.subspan(slice.size());
            arrow::Int64Builder ids;
            arrow::Date32Builder dates;
            arrow::Int8Builder types;
            arrow::DoubleBuilder amounts, rates, fractions;
            for (arrow::ArrayBuilder* builder : std::array<arrow::ArrayBuilder*, 6>{&ids, &dates, &types, &amounts, &rates, &fractions})
                checked(builder->Reserve(slice.size()));
            for (const auto& flow : slice) {
                ids.UnsafeAppend(flow.instrument_id);
                dates.UnsafeAppend(flow.date);
                types.UnsafeAppend(flow.type == FlowType::Principal ? 0 : 1);
                amounts.UnsafeAppend(rounding ? round_money(flow.amount) : flow.amount);
                rates.UnsafeAppend(flow.rate_used);
                fractions.UnsafeAppend(flow.year_fraction);
            }
            auto labels = checked(arrow::DictionaryArray::FromArrays(schema->field(2)->type(), checked(types.Finish()), dictionary));
            auto batch = arrow::RecordBatch::Make(schema, slice.size(), {
                checked(ids.Finish()), checked(dates.Finish()), labels, checked(amounts.Finish()),
                checked(rates.Finish()), checked(fractions.Finish())});
            if (parquet_writer) checked(parquet_writer->WriteRecordBatch(*batch));
            else checked(ipc_writer->WriteRecordBatch(*batch));
        }
    }

    void close() {
        if (closed) return;
        if (parquet_writer) { checked(parquet_writer->Close()); parquet_writer.reset(); }
        if (ipc_writer) { checked(ipc_writer->Close()); ipc_writer.reset(); }
        checked(output->Close());
        output.reset();
        std::filesystem::rename(utf8_path(temporary), utf8_path(target));
        closed = true;
    }
};

ColumnarFlowWriter::ColumnarFlowWriter(const std::string& path, const std::string& format,
                                       const std::string& compression, bool rounding, TaskPool* pool)
    : impl_(std::make_unique<Impl>()) { impl_->open(path, format, compression, rounding, pool); }
ColumnarFlowWriter::~ColumnarFlowWriter() = default;
void ColumnarFlowWriter::write(std::span<const CashFlow> flows) { impl_->write(flows); }
void ColumnarFlowWriter::close() { impl_->close(); }

#else
bool columnar_available() { return false; }
namespace { [[noreturn]] void unavailable() { throw std::runtime_error("Rebuild with CFCORE_WITH_ARROW=ON for Arrow/Parquet support"); } }
struct ColumnarDealReader::Impl {};
struct ColumnarFlowWriter::Impl {};
ColumnarDealReader::ColumnarDealReader(const std::string&, const std::string&) { unavailable(); }
ColumnarDealReader::~ColumnarDealReader() = default;
bool ColumnarDealReader::next_batch(size_t, std::vector<Deal>&, DealArena&, std::vector<DealError>&) { unavailable(); }
ColumnarFlowWriter::ColumnarFlowWriter(const std::string&, const std::string&, const std::string&, bool, TaskPool*) { unavailable(); }
ColumnarFlowWriter::~ColumnarFlowWriter() = default;
void ColumnarFlowWriter::write(std::span<const CashFlow>) { unavailable(); }
void ColumnarFlowWriter::close() { unavailable(); }
#endif
}  // namespace cfcore
