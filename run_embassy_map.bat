@echo off
echo Setting up Embassy Network Dash...
REM If a virtualenv exists in .venv, activate it
if exist ".venv\Scripts\activate.bat" (
	call .venv\Scripts\activate.bat
) else (
	echo No virtualenv detected; using system Python
)

python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python embassy_dash.py
pause