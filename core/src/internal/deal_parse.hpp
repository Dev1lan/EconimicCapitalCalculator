#pragma once

#include <string>
#include "cfcore/engine.hpp"

namespace cfcore::detail {
inline constexpr const char* kRequiredColumns[] = {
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
    repricing_final_rate_schedule,
    count
};

inline constexpr const char* kOptionalColumns[] = {
    "indicator_lag_days", "indicator_lag_cd", "repricing_final_rate_schedule"
};

struct RowError {};
double require_double(const std::string&);
int64_t require_int(const std::string&);
int32_t require_int32(const std::string&);
std::optional<double> optional_double(const std::string&);
Date require_date(const std::string&);
PaymentRule parse_rule(const std::string&, const std::string&, const std::string&, Date);
Span parse_dates(const std::string&, std::vector<Date>&);
Span parse_principal(const std::string&, std::vector<PrincipalItem>&);
Span parse_resets(const std::string&, const std::string&, std::vector<ResetItem>&);
AmortizationType parse_amortization(const std::string&);
RateType parse_rate_type(const std::string&);
DayCount parse_day_count(const std::string&);
Side parse_side(const std::string&);
}  // namespace cfcore::detail
