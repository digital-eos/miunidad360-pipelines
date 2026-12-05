@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo.
echo === MiUnidad360 - instalacion del conversor IFC a GLB ===
echo.

rem --- 1. Python ---
set "PY="
where py >nul 2>&1 && set "PY=py -3"
if not defined PY (where python >nul 2>&1 && set "PY=python")
if not defined PY (
  echo [ERROR] No encuentro Python. Instalalo desde python.org y marca "Add Python to PATH".
  goto :fin
)
echo [1/3] Python encontrado:
%PY% --version

rem --- 2. Entorno virtual + librerias Python ---
if not exist ".venv\Scripts\python.exe" (
  echo [2/3] Creando el entorno .venv ...
  %PY% -m venv .venv || (echo [ERROR] No se pudo crear el entorno virtual. & goto :fin)
)
echo [2/3] Instalando ifcopenshell, trimesh, shapely ... (puede tardar unos minutos)
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt || (echo [ERROR] Fallo la instalacion de las librerias Python. & goto :fin)

rem --- 3. gltf-transform (compresion), via npm ---
where npm >nul 2>&1
if errorlevel 1 (
  echo [3/3] npm no esta instalado: el conversor funcionara, pero los GLB saldran sin comprimir.
  echo       Para comprimir, instala Node.js LTS desde nodejs.org y vuelve a ejecutar instalar.bat
) else (
  echo [3/3] Instalando gltf-transform con npm ...
  call npm install --no-fund --no-audit || echo [AVISO] npm fallo: los GLB saldran sin comprimir.
)

echo.
echo Instalacion terminada. Prueba con:
echo    convertir.bat ruta\al\proyecto.ifc
:fin
echo.
pause
