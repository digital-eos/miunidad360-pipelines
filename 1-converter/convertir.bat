@echo off
chcp 65001 >nul
setlocal
set "PYTHONIOENCODING=utf-8"
set "AQUI=%~dp0"

if "%~1"=="" (
  echo.
  echo Uso:
  echo    convertir.bat proyecto.ifc
  echo    convertir.bat diseno.ifc --planificacion obra.ifc
  echo    convertir.bat proyecto.ifc --salida C:\ruta\de\salida
  echo.
  echo Tambien podes arrastrar un archivo .ifc sobre convertir.bat
  echo El resultado queda en la carpeta "salidas\nombre_del_ifc".
  echo.
  pause
  exit /b 1
)

if not exist "%AQUI%.venv\Scripts\python.exe" (
  echo [ERROR] Primero ejecuta instalar.bat
  pause
  exit /b 1
)

"%AQUI%.venv\Scripts\python.exe" "%AQUI%convertir_ifc.py" %*
set "RC=%ERRORLEVEL%"

rem pausa solo si se abrio desde el Explorador (doble clic o arrastrando un archivo)
echo(%cmdcmdline%| findstr /c:"\"\"" >nul && pause
exit /b %RC%
