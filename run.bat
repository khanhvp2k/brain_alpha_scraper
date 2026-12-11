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
"%PY%" -c "import streamlit, pandas, qrcode, PIL" 2>nul || (
  echo [setup] Cai thu vien GUI ...
  "%PY%" -m pip install -q -e .[qr,gui]
)
"%PY%" -m streamlit run gui_app.py --server.address localhost --browser.gatherUsageStats false
goto end
:menu
echo 1) Login (consultant quet mat)
echo 2) Cao alpha da simulate
echo 3) Cao alpha da submit (ACTIVE)
echo 4) Cao alpha da submit (ALL)
echo 5) Dump raw toan bo alpha
set /p C=Chon: 
if "%C%"=="1" "%PY%" -m brain_scraper login
if "%C%"=="2" (
  set /p R=Region [USA]: 
  set /p U=Universe [TOP3000]: 
  set /p F=Tu ngay YYYY-MM-DD [30 ngay truoc]: 
  set /p T=Den ngay YYYY-MM-DD [hom nay]: 
  call :sim
)
if "%C%"=="3" "%PY%" -m brain_scraper submitted
if "%C%"=="4" "%PY%" -m brain_scraper submitted --status ALL
if "%C%"=="5" "%PY%" scripts\dump_raw_alphas.py
goto end
:sim
set A=
if defined R set A=%A% --region %R%
if defined U set A=%A% --universe %U%
if defined F set A=%A% --from %F%
if defined T set A=%A% --to %T%
"%PY%" -m brain_scraper simulated %A%
exit /b
:end
pause
