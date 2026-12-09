include(arrow.cmake)
add_library(cfcore STATIC
  src/cashflow.cpp
  src/csv_io.cpp
  src/columnar_io.cpp
  src/date.cpp
  src/engine.cpp
  src/finance.cpp
  src/prepayment.cpp
  src/risk.cpp
  src/schedule.cpp
  src/validate.cpp
)
target_include_directories(cfcore PUBLIC include PRIVATE src)
if(CFCORE_WITH_ARROW)
  target_compile_definitions(cfcore PRIVATE CFCORE_WITH_ARROW=1)
  target_link_libraries(cfcore PUBLIC ${CFCORE_COLUMNAR_LIBRARIES})
endif()

# Настройки вычислений наследуются всеми, кто линкуется с ядром, включая тесты.
add_library(cfcore_options INTERFACE)
if(MSVC)
  target_compile_options(cfcore_options INTERFACE /W4 /fp:precise /utf-8)
else()
  # -ffp-contract=off: компилятор не объединяет a*b+c в одну операцию,
  # иначе результат на ARM и x86 будет отличаться.
  # -fno-fast-math: без него пропадает компенсация в суммировании Ньюмана.
  target_compile_options(cfcore_options INTERFACE
    -Wall -Wextra -Wpedantic -ffp-contract=off -fno-fast-math)
  if(CFCORE_SANITIZE)
    target_compile_options(cfcore_options INTERFACE
      -fsanitize=address,undefined -fno-omit-frame-pointer)
    target_link_options(cfcore_options INTERFACE -fsanitize=address,undefined)
  endif()
endif()
target_link_libraries(cfcore PUBLIC cfcore_options)

# Сначала ищем установленный GoogleTest, иначе скачиваем.
find_package(GTest QUIET)
if(NOT GTest_FOUND)
  include(FetchContent)
  FetchContent_Declare(googletest
    URL https://github.com/google/googletest/archive/refs/tags/v1.17.0.tar.gz)
  FetchContent_MakeAvailable(googletest)
endif()

add_executable(cfcore_cli cli/main.cpp cli/prepayment_cli.cpp)
set_target_properties(cfcore_cli PROPERTIES OUTPUT_NAME cfcore)
target_link_libraries(cfcore_cli PRIVATE cfcore)
if(MINGW)
  target_link_options(cfcore_cli PRIVATE -municode)
endif()

include(GoogleTest)
add_executable(cfcore_tests
  tests/test_cashflow.cpp
  tests/test_contracts.cpp
  tests/test_csv.cpp
  tests/test_date.cpp
  tests/test_engine.cpp
  tests/test_finance.cpp
  tests/test_golden.cpp
  tests/test_validate.cpp
)
target_link_libraries(cfcore_tests PRIVATE cfcore GTest::gtest_main)
target_compile_definitions(cfcore_tests PRIVATE
  CFCORE_TEST_DATA_DIR="${CMAKE_CURRENT_SOURCE_DIR}/tests/data"
  CFCORE_GOLDEN_DIR="${CMAKE_SOURCE_DIR}/data/golden")
gtest_discover_tests(cfcore_tests)

find_package(Python3 QUIET COMPONENTS Interpreter)
if(Python3_Interpreter_FOUND)
  set(CFCORE_CLI_TEST_COMMAND "${Python3_EXECUTABLE}" -X utf8
      "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_cli.py" "$<TARGET_FILE:cfcore_cli>")
  add_test(NAME Cli.PathsAndManifest COMMAND ${CFCORE_CLI_TEST_COMMAND}
    Cli.test_unicode_paths_and_manifest Cli.test_manifest_round_trips_native_path)
  add_test(NAME Cli.RepricingAndTrace COMMAND ${CFCORE_CLI_TEST_COMMAND}
    Cli.test_repricing_reports_keep_financial_exports_identical Cli.test_trace_records_implicit_final_interest)
  add_test(NAME Cli.Irrbb COMMAND ${CFCORE_CLI_TEST_COMMAND}
    Cli.test_irrbb_allocations Cli.test_irrbb_incomplete_diagnostics)
  add_test(NAME Cli.Prepayment COMMAND ${CFCORE_CLI_TEST_COMMAND}
    Cli.test_prepayment_scenarios_and_conservation Cli.test_prepayment_validation_and_portfolio_rates)
  add_test(NAME Cli.Pipeline COMMAND ${CFCORE_CLI_TEST_COMMAND}
    Cli.test_pipeline_multiple_batches_keep_order_errors_and_trace
    Cli.test_csv_reordered_columns_and_empty_cells)
  if(CFCORE_WITH_ARROW AND CFCORE_PYARROW_PYTHON)
    add_test(NAME Cli.Columnar COMMAND "${CFCORE_PYARROW_PYTHON}" -m pytest
      "${CMAKE_SOURCE_DIR}/cf-normalizer/tests/test_columnar_integration.py" -q)
    set_tests_properties(Cli.Columnar PROPERTIES
      ENVIRONMENT "CFCORE_BIN=$<TARGET_FILE:cfcore_cli>")
  endif()
  if(NOT WIN32)
    add_test(NAME Cli.ManifestEscapesSpecialCharacters COMMAND ${CFCORE_CLI_TEST_COMMAND}
      Cli.test_manifest_escapes_quotes_backslashes_and_controls)
  endif()
endif()
