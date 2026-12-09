#include <gtest/gtest.h>

#include <limits>
#include <atomic>
#include <future>

#include "cfcore/task_pool.hpp"

#include "test_helpers.hpp"

using namespace cfcore;
using namespace cfcore::testing;

namespace {

std::vector<Deal> mixed_portfolio(int count) {
    std::vector<Deal> deals;
    for (int i = 0; i < count; ++i) {
        const auto type = static_cast<AmortizationType>(i % 2);  // ANN или RGM
        Deal deal = base_deal(type);
        deal.instrument_id = i + 1;
        deal.portfolio_key = i % 3;
        deal.side = i % 5 == 0 ? Side::Liability : Side::Asset;
        deal.outstanding_principal = 1000.0 + i * 37.13;
        deal.rate = 0.05 + (i % 11) * 0.01;
        deals.push_back(deal);
    }
    return deals;
}

}  // namespace

TEST(Bucketizer, UpperBoundIsInclusive) {
    const Date report = from_ymd(2022, 8, 31);
    const Bucketizer b(report);
    EXPECT_EQ(b.bucket(report), 0);
    EXPECT_EQ(b.bucket(report + 1), 1);
    EXPECT_EQ(b.bucket(from_ymd(2022, 9, 30)), 1);   // 31.08 + 1 мес. обрезается до 30.09
    EXPECT_EQ(b.bucket(from_ymd(2022, 10, 1)), 2);
    EXPECT_EQ(b.bucket(from_ymd(2022, 11, 30)), 2);
    EXPECT_EQ(b.bucket(from_ymd(2023, 8, 31)), 5);
    EXPECT_EQ(b.bucket(from_ymd(2023, 9, 1)), 6);
    EXPECT_EQ(b.bucket(from_ymd(2042, 8, 31)), 17);
    EXPECT_EQ(b.bucket(from_ymd(2042, 9, 1)), 18);
}

TEST(Bucketizer, CoversEvery8mrBoundary) {
    const Date report = from_ymd(2022, 8, 31);
    const Bucketizer bucketizer(report);
    const Date dates[] = {
        from_ymd(2022, 9, 30), from_ymd(2022, 11, 30), from_ymd(2023, 2, 28),
        from_ymd(2023, 5, 31), from_ymd(2023, 8, 31), from_ymd(2024, 2, 29),
        from_ymd(2024, 8, 31), from_ymd(2025, 8, 31), from_ymd(2026, 8, 31),
        from_ymd(2027, 8, 31), from_ymd(2028, 8, 31), from_ymd(2029, 8, 31),
        from_ymd(2030, 8, 31), from_ymd(2031, 8, 31), from_ymd(2032, 8, 31),
        from_ymd(2037, 8, 31), from_ymd(2042, 8, 31),
    };
    EXPECT_EQ(bucketizer.bucket(report), 0);
    EXPECT_EQ(bucketizer.bucket(report + 1), 1);
    for (int i = 0; i < 17; ++i) {
        EXPECT_EQ(bucketizer.bucket(dates[i]), i + 1);
        EXPECT_EQ(bucketizer.bucket(dates[i] + 1), i + 2);
    }
    EXPECT_EQ(bucketizer.bucket(from_ymd(2060, 1, 1)), 18);
}

TEST(Aggregate, SplitsPrincipalAndInterestByBucket) {
    const Deal deal = deal_one();
    const std::vector<CashFlow> flows = {
        {1, from_ymd(2022, 10, 22), FlowType::Principal, 100.0, 0.0, 0.0},
        {1, from_ymd(2022, 11, 22), FlowType::Principal, 50.0, 0.0, 0.0},
        {1, from_ymd(2022, 11, 22), FlowType::Interest, 7.0, 0.0, 0.0},
    };
    Accumulator accumulator;
    aggregate(deal, flows, Bucketizer(deal.report_date), accumulator);
    const BucketTotals vector = accumulator.totals().begin()->second;
    EXPECT_DOUBLE_EQ(vector.principal[2], 150.0);
    EXPECT_DOUBLE_EQ(vector.interest[2], 7.0);
}

TEST(Aggregate, KeysAreSeparatedByPortfolioAndSide) {
    Deal asset = deal_one();
    Deal liability = deal_one();
    liability.side = Side::Liability;
    const std::vector<CashFlow> flows = {{1, from_ymd(2022, 10, 22), FlowType::Principal, 1.0, 0.0, 0.0}};
    Accumulator accumulator;
    const Bucketizer bucketizer(asset.report_date);
    aggregate(asset, flows, bucketizer, accumulator);
    aggregate(liability, flows, bucketizer, accumulator);
    EXPECT_EQ(accumulator.totals().size(), 2u);
}

TEST(Portfolio, ResultDoesNotDependOnThreadCount) {
    const auto deals = mixed_portfolio(5000);
    const auto reference = run_portfolio(deals, {}, Policy{}, {1, true}).accumulator.totals();
    for (const int threads : {2, 16}) {
        const auto result = run_portfolio(deals, {}, Policy{}, {threads, true});
        const auto totals = result.accumulator.totals();
        ASSERT_EQ(totals.size(), reference.size());
        for (const auto& [key, vector] : reference) {
            const BucketTotals& other = totals.at(key);
            for (int k = 0; k < kBucketCount; ++k) {
                // Строгое равенство: это проверка детерминизма, а не точности.
                ASSERT_EQ(vector.principal[k], other.principal[k]);
                ASSERT_EQ(vector.interest[k], other.interest[k]);
            }
        }
    }
}

TEST(TaskPool, FailureJoinsEveryTaskAndPoolRemainsUsable) {
    TaskPool pool(2);
    std::atomic<int> completed{0};
    EXPECT_THROW(pool.parallel_for(32, [&](size_t i) {
        if (i == 0) throw std::runtime_error("injected failure");
        ++completed;
    }), std::runtime_error);
    EXPECT_EQ(completed.load(), 31);
    EXPECT_EQ(pool.submit([] { return 42; }).get(), 42);
}

TEST(TaskPool, ConcurrentCoordinatorsShareWorkersWithoutLosingTasks) {
    TaskPool pool(2);
    std::atomic<size_t> sum{0};
    const auto coordinator = [&] {
        pool.parallel_for(100, [&](size_t i) { sum.fetch_add(i); });
    };
    auto other = std::async(std::launch::async, coordinator);
    coordinator();
    other.get();
    EXPECT_EQ(sum.load(), 9900u);
}

TEST(Portfolio, SharedPoolPreservesFlowsAndExactReductionOrder) {
    const auto deals = mixed_portfolio(5000);
    const auto reference = run_portfolio(deals, {}, Policy{}, {1, true});
    for (const int threads : {1, 2, 8}) {
        TaskPool pool(threads);
        RunOptions options{threads, true};
        options.task_pool = &pool;
        const auto result = run_portfolio(deals, {}, Policy{}, options);
        ASSERT_EQ(result.flows.size(), reference.flows.size());
        for (size_t i = 0; i < result.flows.size(); ++i) {
            const auto& a = result.flows[i];
            const auto& b = reference.flows[i];
            ASSERT_EQ(a.instrument_id, b.instrument_id);
            ASSERT_EQ(a.date, b.date);
            ASSERT_EQ(a.type, b.type);
            ASSERT_EQ(a.amount, b.amount);
            ASSERT_EQ(a.rate_used, b.rate_used);
            ASSERT_EQ(a.year_fraction, b.year_fraction);
        }
        const auto totals = result.accumulator.totals();
        for (const auto& [key, values] : reference.accumulator.totals()) {
            for (int k = 0; k < kBucketCount; ++k) {
                ASSERT_EQ(totals.at(key).principal[k], values.principal[k]);
                ASSERT_EQ(totals.at(key).interest[k], values.interest[k]);
            }
        }
    }
}

TEST(Portfolio, FlowsKeepDealOrderForAnyThreadCount) {
    const auto deals = mixed_portfolio(3000);
    const auto flows = run_portfolio(deals, {}, Policy{}, {8, true}).flows;
    for (size_t i = 1; i < flows.size(); ++i) {
        ASSERT_LE(flows[i - 1].instrument_id, flows[i].instrument_id);
    }
}

TEST(Portfolio, BucketTotalsEqualSumOfFlows) {
    const auto deals = mixed_portfolio(2000);
    const auto result = run_portfolio(deals, {}, Policy{}, {4, true});
    double from_flows = 0.0;
    for (const CashFlow& flow : result.flows) {
        from_flows += flow.amount;
    }
    double from_buckets = 0.0;
    for (const auto& [key, vector] : result.accumulator.totals()) {
        for (int k = 0; k < kBucketCount; ++k) {
            from_buckets += vector.principal[k] + vector.interest[k];
        }
    }
    EXPECT_NEAR(from_flows, from_buckets, 1e-6);
}

TEST(Portfolio, EveryDealIsRepaid) {
    const auto deals = mixed_portfolio(2000);
    for (const DealSummary& summary : run_portfolio(deals, {}, Policy{}, {4, false}).summaries) {
        EXPECT_NEAR(summary.total_principal, summary.opening_principal, 1e-6);
        EXPECT_EQ(summary.closing_balance, 0.0);
    }
}

TEST(Portfolio, BadDealIsIsolatedAndDoesNotPoisonBuckets) {
    auto deals = mixed_portfolio(100);
    deals[10].outstanding_principal = std::numeric_limits<double>::quiet_NaN();
    deals[20].maturity_date = deals[20].report_date;
    const auto result = run_portfolio(deals, {}, Policy{}, {4, false});
    ASSERT_EQ(result.errors.size(), 2u);
    EXPECT_EQ(result.errors[0].instrument_id, 11);
    EXPECT_EQ(result.errors[0].code, ErrorCode::InvalidNumber);
    EXPECT_EQ(result.errors[1].code, ErrorCode::InvalidDate);
    EXPECT_EQ(result.summaries.size(), 98u);
    for (const auto& [key, vector] : result.accumulator.totals()) {
        for (int k = 0; k < kBucketCount; ++k) {
            ASSERT_TRUE(std::isfinite(vector.principal[k]));
        }
    }
}

TEST(Portfolio, EmptyInputGivesEmptyResult) {
    const auto result = run_portfolio({}, {}, Policy{}, {4, true});
    EXPECT_TRUE(result.errors.empty());
    EXPECT_TRUE(result.accumulator.totals().empty());
}
