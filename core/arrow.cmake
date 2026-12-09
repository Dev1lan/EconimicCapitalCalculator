option(CFCORE_WITH_ARROW "Enable Arrow IPC and Parquet input/output" ON)
if(NOT CFCORE_WITH_ARROW)
  return()
endif()

find_package(Arrow 26 CONFIG QUIET)
find_package(Parquet 26 CONFIG QUIET)
if(TARGET Arrow::arrow_shared AND TARGET Parquet::parquet_shared)
  set(CFCORE_COLUMNAR_LIBRARIES Arrow::arrow_shared Parquet::parquet_shared)
elseif(TARGET Arrow::arrow_static AND TARGET Parquet::parquet_static)
  set(CFCORE_COLUMNAR_LIBRARIES Arrow::arrow_static Parquet::parquet_static)
else()
  # A PyArrow wheel already contains the native headers/shared libraries.
  # This fallback avoids building Arrow itself on a development Mac/Linux host.
  if(WIN32)
    message(FATAL_ERROR "Install Arrow/Parquet CMake packages or use -DCFCORE_WITH_ARROW=OFF")
  endif()
  if(EXISTS "${CMAKE_SOURCE_DIR}/.venv/bin/python")
    set(_cf_python_default "${CMAKE_SOURCE_DIR}/.venv/bin/python")
  else()
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    set(_cf_python_default "${Python3_EXECUTABLE}")
  endif()
  set(CFCORE_PYARROW_PYTHON "${_cf_python_default}" CACHE FILEPATH "Python with PyArrow native libraries")
  execute_process(COMMAND "${CFCORE_PYARROW_PYTHON}" -c
    "import pathlib,sys,pyarrow as p; assert int(p.__version__.split('.')[0]) >= 26, 'PyArrow >=26 is required'; d=pathlib.Path(p.get_library_dirs()[0]); ext='.*.dylib' if sys.platform=='darwin' else '.so.*'; print(p.get_include()); print(sorted(d.glob('libarrow'+ext))[0]); print(sorted(d.glob('libparquet'+ext))[0])"
    OUTPUT_VARIABLE _cf_arrow_paths OUTPUT_STRIP_TRAILING_WHITESPACE
    ERROR_VARIABLE _cf_arrow_error RESULT_VARIABLE _cf_arrow_status)
  if(NOT _cf_arrow_status EQUAL 0)
    message(FATAL_ERROR "Arrow/Parquet not found. Install cf-normalizer dependencies, set CFCORE_PYARROW_PYTHON, or disable CFCORE_WITH_ARROW. ${_cf_arrow_error}")
  endif()
  string(REPLACE "\n" ";" _cf_arrow_paths "${_cf_arrow_paths}")
  list(GET _cf_arrow_paths 0 _cf_arrow_include)
  list(GET _cf_arrow_paths 1 _cf_arrow_library)
  list(GET _cf_arrow_paths 2 _cf_parquet_library)
  add_library(cf_arrow SHARED IMPORTED)
  set_target_properties(cf_arrow PROPERTIES IMPORTED_LOCATION "${_cf_arrow_library}"
    INTERFACE_INCLUDE_DIRECTORIES "${_cf_arrow_include}")
  add_library(cf_parquet SHARED IMPORTED)
  set_target_properties(cf_parquet PROPERTIES IMPORTED_LOCATION "${_cf_parquet_library}"
    INTERFACE_INCLUDE_DIRECTORIES "${_cf_arrow_include}" INTERFACE_LINK_LIBRARIES cf_arrow)
  set(CFCORE_COLUMNAR_LIBRARIES cf_arrow cf_parquet)
  message(STATUS "Using PyArrow native libraries: ${_cf_arrow_library}")
endif()
