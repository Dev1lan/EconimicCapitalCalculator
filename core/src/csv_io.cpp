#include "cfcore/csv_io.hpp"

#include <algorithm>
#include <cerrno>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <filesystem>
#include <limits>
#include <sstream>
#include <span>
#include <stdexcept>

#include "cfcore/date.hpp"

namespace cfcore {

namespace {

constexpr char kDelimiter = ';';

const char* const kRequiredColumns[] = {
    "deal_id", "report_dttm", "discriminator", "currency_id", "side", "portfolio_key",
    "current_principal_amt", "deal_dttm", "maturity_dttm", "rate_type_cd", "interest_rate",
    "base_indicator_rate", "cap_limit_interest_rate", "floor_limit_interest_rate",
    "accrued_interest", "day_convention_cd",
    "interest_payment_rule_start_dttm", "interest_payment_rule_period_cd", "interest_payment_rule_day_num",
    "regular_payment_rule_start_dttm", "regular_payment_rule_period_cd", "regular_payment_rule_day_num",
    "repricing_rule_start_dttm", "repricing_rule_period_cd", "repricing_rule_day_num",
    "interest_payment", "principal_payment", "repricing_dttm_schedule",
    "repricing_dttm_rate_schedule_fixed",
};

enum class Field {
    deal_id,
    report_dttm,
    discriminator,
    currency_id,
    side,
    portfolio_key,
    current_principal_amt,
    deal_dttm,
    maturity_dttm,
    rate_type_cd,
    interest_rate,
    base_indicator_rate,
    cap_limit_interest_rate,
    floor_limit_interest_rate,
    accrued_interest,
    day_convention_cd,
    interest_payment_rule_start_dttm,
    interest_payment_rule_period_cd,
    interest_payment_rule_day_num,
    regular_payment_rule_start_dttm,
    regular_payment_rule_period_cd,
    regular_payment_rule_day_num,
    repricing_rule_start_dttm,
    repricing_rule_period_cd,
    repricing_rule_day_num,
    interest_payment,
    principal_payment,
    repricing_dttm_schedule,
    repricing_dttm_rate_schedule_fixed,
    indicator_lag_days,
    indicator_lag_cd,
    repricing_final_rate_schedule
};

const char* const kOptionalColumns[] = {
    "indicator_lag_days", "indicator_lag_cd", "repricing_final_rate_schedule"
};

// Ошибка разбора одной строки: файл продолжает читаться.
struct RowError {};

std::vector<std::string> split(const std::string& line, char delimiter) {
    std::vector<std::string> cells;
    size_t first = 0;
    while (first < line.size()) {
        const size_t end = line.find(delimiter, first);
        cells.emplace_back(line, first, (end == std::string::npos ? line.size() : end) - first);
        if (end == std::string::npos) break;
        first = end + 1;
    }
    if (!line.empty() && line.back() == delimiter) cells.emplace_back();
    return cells;
}

// Строка без завершающего \r: файлы из Windows и Python приходят с CRLF.
bool read_line(std::istream& stream, std::string& line) {
    if (!std::getline(stream, line)) {
        return false;
    }
    if (!line.empty() && line.back() == '\r') {
        line.pop_back();
    }
    return true;
}

std::filesystem::path path_from_utf8(const std::string& text) {
    return std::filesystem::path(std::u8string(text.begin(), text.end()));
}

double require_double(const std::string& text) {
    char* end = nullptr;
    errno = 0;
    const double value = std::strtod(text.c_str(), &end);
    if (end == text.c_str() || end != text.c_str() + text.size() ||
        (errno == ERANGE && value == 0.0)) {
        throw RowError{};
    }
    return value;
}

int64_t require_int(const std::string& text) {
    char* end = nullptr;
    errno = 0;
    const long long value = std::strtoll(text.c_str(), &end, 10);
    if (end == text.c_str() || end != text.c_str() + text.size() || errno == ERANGE) {
        throw RowError{};
    }
    return value;
}

int32_t require_int32(const std::string& text) {
    const int64_t value = require_int(text);
    if (value < std::numeric_limits<int32_t>::min() || value > std::numeric_limits<int32_t>::max()) {
        throw RowError{};
    }
    return static_cast<int32_t>(value);
}

std::optional<double> optional_double(const std::string& text) {
    return text.empty() ? std::nullopt : std::optional<double>(require_double(text));
}

Date require_date(const std::string& text) {
    Date date = 0;
    if (!parse_date(text, date)) {
        throw RowError{};
    }
    return date;
}

// Формат периода: 1M, 45D или ENDDATE. Пусто: правила нет.
PaymentRule parse_rule(const std::string& start, const std::string& period, const std::string& day,
                       Date default_start) {
    PaymentRule rule;
    if (period.empty()) {
        return rule;
    }
    rule.start = start.empty() ? default_start : require_date(start);
    rule.day = day.empty() ? 0 : require_int32(day);
    if (period == "ENDDATE") {
        rule.kind = PaymentRule::Kind::EndDate;
        return rule;
    }
    const char unit = period.back();
    if (unit != 'M' && unit != 'D') {
        throw RowError{};
    }
    rule.kind = unit == 'M' ? PaymentRule::Kind::Months : PaymentRule::Kind::Days;
    rule.period = require_int32(period.substr(0, period.size() - 1));
    return rule;
}

// Списки разделены пробелами, пара внутри элемента: дата,значение.
Span parse_dates(const std::string& text, std::vector<Date>& target) {
    const auto offset = static_cast<uint32_t>(target.size());
    for (const std::string& item : split(text, ' ')) {
        if (!item.empty()) {
            target.push_back(require_date(item));
        }
    }
    return {offset, static_cast<uint32_t>(target.size() - offset)};
}

Span parse_principal(const std::string& text, std::vector<PrincipalItem>& target) {
    const auto offset = static_cast<uint32_t>(target.size());
    for (const std::string& item : split(text, ' ')) {
        if (item.empty()) {
            continue;
        }
        const auto parts = split(item, ',');
        if (parts.size() != 2) {
            throw RowError{};
        }
        target.push_back({require_date(parts[0]), require_double(parts[1])});
    }
    return {offset, static_cast<uint32_t>(target.size() - offset)};
}

Span parse_resets(const std::string& dates, const std::string& fixed, std::vector<ResetItem>& target) {
    const auto offset = static_cast<uint32_t>(target.size());
    for (const std::string& item : split(dates, ' ')) {
        if (!item.empty()) {
            target.push_back({require_date(item), std::nullopt});
        }
    }
    for (const std::string& item : split(fixed, ' ')) {
        if (item.empty()) {
            continue;
        }
        const auto parts = split(item, ',');
        if (parts.size() != 2) {
            throw RowError{};
        }
        target.push_back({require_date(parts[0]), require_double(parts[1])});
    }
    std::stable_sort(target.begin() + offset, target.end(),
                     [](const ResetItem& a, const ResetItem& b) { return a.date < b.date; });
    return {offset, static_cast<uint32_t>(target.size() - offset)};
}

AmortizationType parse_amortization(const std::string& text) {
    if (text == "ANN") return AmortizationType::ANN;
    if (text == "RGM") return AmortizationType::RGM;
    if (text == "SIMPLE") return AmortizationType::SIMPLE;
    throw RowError{};
}

RateType parse_rate_type(const std::string& text) {
    if (text == "FIXED") return RateType::Fixed;
    if (text == "FLOAT") return RateType::Float;
    throw RowError{};
}

DayCount parse_day_count(const std::string& text) {
    if (text == "ACT_365") return DayCount::Act365;
    if (text == "ACT_ACT_ISDA") return DayCount::ActActIsda;
    throw RowError{};
}

Side parse_side(const std::string& text) {
    if (text == "ASSET") return Side::Asset;
    if (text == "LIABILITY") return Side::Liability;
    throw RowError{};
}

}  // namespace

bool parse_date(const std::string& text, Date& date) {
    int year = 0, month = 0, day = 0;
    char extra = 0;
    if (text.size() != 10) return false;
    const auto digit = [&](size_t i) { return text[i] >= '0' && text[i] <= '9'; };
    if (text[4] == '-' && text[7] == '-' && digit(0) && digit(1) && digit(2) && digit(3) &&
        digit(5) && digit(6) && digit(8) && digit(9)) {
        year = (text[0] - '0') * 1000 + (text[1] - '0') * 100 + (text[2] - '0') * 10 + text[3] - '0';
        month = (text[5] - '0') * 10 + text[6] - '0';
        day = (text[8] - '0') * 10 + text[9] - '0';
    } else if (std::sscanf(text.c_str(), "%4d-%2d-%2d%c", &year, &month, &day, &extra) != 3) {
        // Keep legacy edge-case parsing while accelerating canonical ISO dates.
        return false;
    }
    if (month < 1 || month > 12 || day < 1 || day > days_in_month(year, month)) {
        return false;
    }
    date = from_ymd(year, month, day);
    return true;
}

std::string format_date(Date date) {
    const YearMonthDay ymd = to_ymd(date);
    char buffer[16];
    std::snprintf(buffer, sizeof(buffer), "%04d-%02d-%02d", ymd.year, ymd.month, ymd.day);
    return buffer;
}

CsvDealReader::CsvDealReader(const std::string& path) : file_(path_from_utf8(path)) {
    if (!file_) {
        throw std::runtime_error("не удалось открыть файл: " + path);
    }
    std::string header;
    read_line(file_, header);
    const auto names = split(header, kDelimiter);
    for (size_t i = 0; i < names.size(); ++i) {
        if (!columns_.emplace(names[i], i).second) {
            throw std::runtime_error("повторяющаяся колонка: " + names[i]);
        }
    }
    for (const char* column : kRequiredColumns) {
        if (columns_.count(column) == 0) {
            throw std::runtime_error(std::string("в файле нет колонки ") + column);
        }
    }
    // Resolve names once per file; hot row decoding uses numeric positions.
    for (const auto& names : {std::span<const char* const>(kRequiredColumns),
                              std::span<const char* const>(kOptionalColumns)}) {
        for (const char* name : names) {
            const auto column = columns_.find(name);
            field_indices_.push_back(column == columns_.end() ? columns_.size() : column->second);
        }
    }
}

bool CsvDealReader::next_batch(size_t max_deals, std::vector<Deal>& deals, DealArena& arena,
                               std::vector<DealError>& errors) {
    deals.clear();
    arena.interest_dates.clear();
    arena.principal_items.clear();
    arena.reset_items.clear();

    std::string line;
    // Keep cell capacities between rows. The normalized format is unquoted;
    // extra columns are ignored and missing columns stay empty, as before.
    std::vector<std::string> cells(columns_.size());
    bool read_any = false;
    while (deals.size() < max_deals && read_line(file_, line)) {
        if (line.empty()) {
            continue;
        }
        read_any = true;
        size_t first = 0;
        for (auto& value : cells) {
            if (first > line.size()) {
                value.clear();
                continue;
            }
            const size_t end = line.find(kDelimiter, first);
            value.assign(line.data() + first,
                         (end == std::string::npos ? line.size() : end) - first);
            first = end == std::string::npos ? line.size() + 1 : end + 1;
        }
        const std::string empty;
        const auto cell = [&](Field field) -> const std::string& {
            const size_t index = field_indices_[static_cast<size_t>(field)];
            return index == columns_.size() ? empty : cells[index];
        };

        Deal deal;
        // Даже без остальных полей ошибка должна указывать на сделку.
        deal.instrument_id = std::strtoll(cell(Field::deal_id).c_str(), nullptr, 10);
        const size_t interest_size = arena.interest_dates.size();
        const size_t principal_size = arena.principal_items.size();
        const size_t reset_size = arena.reset_items.size();
        try {
            if (cell(Field::currency_id) != "RUB") {
                errors.push_back({deal.instrument_id, ErrorCode::Unsupported});
                continue;
            }
            deal.instrument_id = require_int(cell(Field::deal_id));
            deal.portfolio_key = require_int32(cell(Field::portfolio_key));
            deal.side = parse_side(cell(Field::side));
            deal.outstanding_principal = require_double(cell(Field::current_principal_amt));
            deal.report_date = require_date(cell(Field::report_dttm));
            deal.start_date = require_date(cell(Field::deal_dttm));
            deal.maturity_date = require_date(cell(Field::maturity_dttm));
            deal.amortization = parse_amortization(cell(Field::discriminator));
            deal.rate_type = parse_rate_type(cell(Field::rate_type_cd));
            deal.day_count = parse_day_count(cell(Field::day_convention_cd));
            deal.rate = require_double(cell(Field::interest_rate));
            deal.indicator_rate = optional_double(cell(Field::base_indicator_rate));
            deal.cap = optional_double(cell(Field::cap_limit_interest_rate));
            deal.floor = optional_double(cell(Field::floor_limit_interest_rate));
            deal.accrued_interest = optional_double(cell(Field::accrued_interest));
            deal.interest_rule = parse_rule(cell(Field::interest_payment_rule_start_dttm),
                                            cell(Field::interest_payment_rule_period_cd),
                                            cell(Field::interest_payment_rule_day_num), deal.start_date);
            deal.principal_rule = parse_rule(cell(Field::regular_payment_rule_start_dttm),
                                             cell(Field::regular_payment_rule_period_cd),
                                             cell(Field::regular_payment_rule_day_num), deal.start_date);
            deal.reset_rule = parse_rule(cell(Field::repricing_rule_start_dttm),
                                         cell(Field::repricing_rule_period_cd),
                                         cell(Field::repricing_rule_day_num), deal.start_date);
            const auto& lag = cell(Field::indicator_lag_days);
            if (!lag.empty()) {
                try {
                    const int64_t days = require_int(lag);
                    if (days < 0 || days > std::numeric_limits<int32_t>::max()) {
                        throw RowError{};
                    }
                    deal.indicator_lag_days = static_cast<int32_t>(days);
                } catch (const RowError&) {
                    errors.push_back({deal.instrument_id, ErrorCode::InvalidIndicatorLag});
                    continue;
                }
            }
            deal.unsupported_indicator_lag = !cell(Field::indicator_lag_cd).empty();
            deal.interest_schedule = parse_dates(cell(Field::interest_payment), arena.interest_dates);
            deal.principal_schedule = parse_principal(cell(Field::principal_payment), arena.principal_items);
            deal.reset_schedule = parse_resets(cell(Field::repricing_dttm_schedule),
                                               cell(Field::repricing_dttm_rate_schedule_fixed),
                                               arena.reset_items);
            deal.final_rate_schedule = parse_resets("", cell(Field::repricing_final_rate_schedule),
                                                    arena.reset_items);
            deals.push_back(deal);
        } catch (const RowError&) {
            arena.interest_dates.resize(interest_size);
            arena.principal_items.resize(principal_size);
            arena.reset_items.resize(reset_size);
            errors.push_back({deal.instrument_id, ErrorCode::ParseError});
        }
    }
    return read_any;
}

std::vector<RateFixing> read_fixings(const std::string& path) {
    std::ifstream file(path_from_utf8(path));
    if (!file) {
        throw std::runtime_error("не удалось открыть файл: " + path);
    }
    std::vector<RateFixing> fixings;
    std::string line;
    if (!read_line(file, line) || (line != "date,value" && line != "\xef\xbb\xbf" "date,value")) {
        throw std::runtime_error("ожидается заголовок date,value: " + path);
    }
    while (read_line(file, line)) {
        const auto parts = split(line, ',');
        try {
            if (parts.size() != 2) {
                throw RowError{};
            }
            const Date date = require_date(parts[0]);
            const double value = require_double(parts[1]);
            if (!std::isfinite(value)) {
                throw RowError{};
            }
            if (!fixings.empty() && date <= fixings.back().date) {
                throw std::runtime_error("даты истории ставки должны строго возрастать: " + line);
            }
            fixings.push_back({date, value});
        } catch (const RowError&) {
            throw std::runtime_error("неверная строка истории ставки: " + line);
        }
    }
    return fixings;
}

}  // namespace cfcore
