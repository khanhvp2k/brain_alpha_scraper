@echo off
REM brain_scraper launcher (Windows). Lan dau tu tao .venv va cai thu vien.
REM   run.bat                -> menu
REM   run.bat login | simulated ... | submitted ... | dump
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo [setup] Tao .venv ...
  where py >nul 2>nul && (py -3 -m venv .venv) || (python -m venv .venv)
  if errorlevel 1 ( echo Khong tim thay Python 3.10+. & pause & exit /b 1 )
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -e .[qr,gui]
)
if not exist ".env" ( copy .env.example .env >nul & echo [setup] Da tao .env - dien username/password roi chay lai. & notepad .env & exit /b 0 )
set PY=.venv\Scripts\python.exe
if "%~1"=="" goto menu
if /i "%~1"=="gui" goto gui
if /i "%~1"=="dump" ( shift & "%PY%" scripts\dump_raw_alphas.py %2 %3 %4 %5 %6 & goto end )
"%PY%" -m brain_scraper %*
goto end
:gui
"%PY%" -c "import streamlit, pandas, qrcode, PIL; v=tuple(int(x) for x in streamlit.__version__.split('.')[:2]); assert v>=(1,46)" 2>nul || (
  echo [setup] Cai thu vien GUI ...
  "%PY%" -m pip install -q -e .[qr,gui]
)
"%PY%" -m streamlit run gui_app.py --server.address localhost --browser.gatherUsageStats false
goto end
:menu
echo 1) Login (consultant quet mat)
echo 2) Cao N alpha da simulate moi nhat
echo 3) Cao N alpha da submit moi nhat
echo 4) Cao TAT CA alpha da submit
echo 5) Mo GUI
set /p C=Chon:
set N=500
if "%C%"=="1" "%PY%" -m brain_scraper login
if "%C%"=="2" ( set /p N=So luong [500]: & call :run simulated )
if "%C%"=="3" ( set /p N=So luong [500]: & call :run submitted )
if "%C%"=="4" "%PY%" -m brain_scraper submitted --all
if "%C%"=="5" goto gui
goto end
:run
"%PY%" -m brain_scraper %1 -n %N%
exit /b
:end
pause
