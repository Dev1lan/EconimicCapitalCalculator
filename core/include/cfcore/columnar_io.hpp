#pragma once

#include <memory>
#include <span>
#include <string>
#include "cfcore/engine.hpp"

namespace cfcore {
// Arrow is hidden behind the implementation so CSV-only builds remain usable.
bool columnar_available();
class ColumnarDealReader {
public:
    ColumnarDealReader(const std::string& path, const std::string& format);
    ~ColumnarDealReader();
    bool next_batch(size_t max_deals, std::vector<Deal>&, DealArena&, std::vector<DealError>&);
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

class ColumnarFlowWriter {
public:
    ColumnarFlowWriter(const std::string& path, const std::string& format,
                       const std::string& compression, bool round_money, TaskPool* pool = nullptr);
    ~ColumnarFlowWriter();
    void write(std::span<const CashFlow> flows);
    // Must succeed before the run is considered complete. Destructor is cleanup only.
    void close();
private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};
}  // namespace cfcore
