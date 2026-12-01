@echo off
setlocal EnableExtensions
pushd "%~dp0.."

rem Stage 2 only. The test Compose project is intentionally different from the
rem development project ("rootlens"). This script never runs `down -v` and
rem never touches the development containers or the pgdata volume.

set "PROJECT=rootlens-stage2-it"
set "COMPOSE_FILE=infra\docker\docker-compose.integration.yml"
set "PY=.venv\Scripts\python.exe"
set "ARTIFACTS=artifacts\integration"
set "RC=1"

if not exist "%ARTIFACTS%" mkdir "%ARTIFACTS%"

call :snapshot before
if errorlevel 1 goto finish

rem Remove only stale containers from this disposable project, without volumes.
call :cleanup
if errorlevel 1 goto finish

docker compose -f "%COMPOSE_FILE%" --project-name "%PROJECT%" up -d --build --wait postgres-test redis-test api-test worker-test
if errorlevel 1 goto startup_failed

set "ROOTLENS_TEST_DATABASE_URL=postgresql+psycopg://rootlens_test@127.0.0.1:55432/rootlens_stage2_contract_test"
set "ROOTLENS_TEST_APP_DATABASE_URL=postgresql+psycopg://rootlens_test@127.0.0.1:55432/rootlens_stage2_app_test"
rem Disposable test-only credential: the integration Redis requires AUTH, exactly like production.
set "ROOTLENS_TEST_REDIS_PASSWORD=stage2-test-only-redis"
set "ROOTLENS_TEST_REDIS_URL=redis://:stage2-test-only-redis@127.0.0.1:56379/15"
set "ROOTLENS_TEST_APP_REDIS_URL=redis://:stage2-test-only-redis@127.0.0.1:56379/0"
set "ROOTLENS_TEST_API_URL=http://127.0.0.1:18000"
set "ROOTLENS_TEST_ADMIN_PASSWORD=stage2-test-only-admin"
set "ROOTLENS_TEST_REQUIRE_ISOLATED_HOST=1"

"%PY%" -m pytest tests\integration tests\adapters\test_optional_integrations.py -v --tb=short
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto tests_passed
echo.
echo Integration pytest failed with exit code %RC%.
goto after

:tests_passed
echo.
echo Integration pytest passed.
goto after

:startup_failed
set "RC=1"
echo.
echo Test stack startup failed; preserving the startup failure exit code.

:after
call :snapshot after
if errorlevel 1 call :mark_state_failure
"%PY%" scripts\dev_state.py compare "%ARTIFACTS%\dev-state-before.json" "%ARTIFACTS%\dev-state-after.json"
if errorlevel 1 call :mark_state_failure

:finish
call :cleanup
echo.
echo Integration run exit code: %RC%
popd
exit /b %RC%

:cleanup
docker compose -f "%COMPOSE_FILE%" --project-name "%PROJECT%" down --remove-orphans >nul 2>&1
exit /b %ERRORLEVEL%

:snapshot
if not exist "%ARTIFACTS%" mkdir "%ARTIFACTS%"
"%PY%" scripts\dev_state.py snapshot "%ARTIFACTS%\dev-state-%~1.json"
exit /b %ERRORLEVEL%

:mark_state_failure
if "%RC%"=="0" set "RC=2"
exit /b 0
