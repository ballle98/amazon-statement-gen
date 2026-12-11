#!/bin/bash
# Build script to create standalone executable on Linux
# This creates a single executable file that includes all dependencies

set -e

echo "Building standalone executable..."
echo "This may take a few minutes..."

# Ensure we're in a virtual environment with all dependencies
if [ ! -d "venv" ]; then
    echo "Virtual environment not found. Running install.sh first..."
    ./install.sh
fi

source venv/bin/activate

if ! python3 -c "import PyInstaller" >/dev/null 2>&1; then
    echo "Error - PyInstaller is not installed in venv." >&2
    echo "Install the pinned build tools with:" >&2
    echo "  python3 -m pip install -r requirements-build.txt" >&2
    exit 1
fi

# Build the executable
pyinstaller --onefile --name asgen asgen.py

echo "Build complete!"
echo "Executable created: dist/asgen ($(du -h dist/asgen | cut -f1))"
echo "You can now run ./dist/asgen directly without any installation!"
