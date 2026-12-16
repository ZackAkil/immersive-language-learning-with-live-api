#!/bin/bash
cd "$(dirname "$0")/.."
# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


# Exit on error
set -e

echo "📦 Installing frontend dependencies..."
npm ci

echo "🐍 Setting up Python virtual environment and installing backend dependencies..."
if [ ! -d "venv" ]; then
    python3 -m venv venv
fi
venv/bin/pip install -r requirements.txt

echo "✅ Installation complete! You can now run ./scripts/dev.sh to start the app."
