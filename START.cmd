@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "py=.venv\Scripts\python.exe"
if /i not "%~1"=="setup-render" if not exist "data\restaurants.json" (
  echo Missing catalogue. Extract the full ZIP or see README.md.
  goto fail
)
if exist "%py%" goto install
py -3.13 -m venv .venv
if errorlevel 1 py -3.12 -m venv .venv
if errorlevel 1 py -3.11 -m venv .venv
if errorlevel 1 goto fail
:install
if /i "%~1"=="setup-render" goto setup_render
"%py%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto fail
set "task="
if "%~1"=="" set "task=launch.py"
if /i "%~1"=="neon" set "task=launch.py neon"
if /i "%~1"=="live" set "task=launch.py start"
if /i "%~1"=="check-live" set "task=launch.py check"
if /i "%~1"=="eval-live" set "task=launch.py eval"
if /i "%~1"=="public" set "task=launch.py public"
if /i "%~1"=="gmail" set "task=order_mail.py"
if /i "%~1"=="test-gmail" set "task=order_mail.py --sample"
if /i "%~1"=="gmail-api" goto oauth
if /i "%~1"=="test-gmail-api" goto oauth
if /i "%~1"=="verify-remote" goto remote
if /i "%~1"=="ollama" goto ollama
if /i "%~1"=="tools" goto ollama
if defined task goto run
echo See README.md for available commands.
exit /b 2
:setup_render
"%py%" -m pip install --disable-pip-version-check google-auth-oauthlib==1.2.2
if errorlevel 1 goto fail
"%py%" order_mail.py --setup-render
goto done
:remote
"%py%" launch.py verify-remote %2
goto done
:oauth
"%py%" -m pip install google-auth-oauthlib==1.2.2
if errorlevel 1 goto fail
set "task=order_mail.py --api"
if /i "%~1"=="test-gmail-api" set "task=order_mail.py --api --test"
goto run
:ollama
set "MODEL_KEY=local"
set "MODEL_URL=http://127.0.0.1:11434/v1/chat/completions"
set "MODEL_NAME=gemma3:4b"
set "NO_PROXY=localhost,127.0.0.1"
set "INPUT_PER_MILLION=0"
set "OUTPUT_PER_MILLION=0"
if /i "%~1"=="tools" (
  set "MODEL_PROTOCOL=tools"
  set "MODEL_NAME=qwen2.5:7b"
)
"%py%" launch.py validate
if errorlevel 1 goto fail
set "task=launch.py"
:run
"%py%" %task%
:done
if errorlevel 1 goto fail
exit /b 0
:fail
echo Check the error above and README.md.
pause
exit /b 1
