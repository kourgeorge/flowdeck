#!/bin/bash
# Setup script for Docker deployment
# This script prepares the environment for running Flowdeck with Docker

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

cd "$REPO_ROOT"

# Colors for output
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

echo -e "${GREEN}=== Flowdeck Docker Setup ===${NC}"

# Check if Docker is installed
if ! command -v docker &> /dev/null; then
    echo -e "${RED}Error: Docker is not installed${NC}"
    echo "Please install Docker from: https://docs.docker.com/get-docker/"
    exit 1
fi

# Check if Docker Compose is installed
if ! command -v docker-compose &> /dev/null && ! docker compose version &> /dev/null; then
    echo -e "${RED}Error: Docker Compose is not installed${NC}"
    echo "Please install Docker Compose from: https://docs.docker.com/compose/install/"
    exit 1
fi

echo -e "${YELLOW}Step 1: Creating required directories${NC}"
mkdir -p data logs
chmod 755 data logs
echo "✓ Created data/ and logs/ directories"

echo -e "${YELLOW}Step 2: Setting up environment file${NC}"
# Compose reads .env from the folder of compose.yml (docker/), not the repo
# root, so a root .env made it fail with "JWT_SECRET is missing a value".
ENV_FILE="docker/.env"
if [ ! -f "$ENV_FILE" ]; then
    if [ -f .env.example ]; then
        cp .env.example "$ENV_FILE"
        echo "✓ Created $ENV_FILE from .env.example"
        echo -e "${YELLOW}⚠ Please edit $ENV_FILE and add your API keys before starting${NC}"
    else
        echo -e "${RED}Error: .env.example not found${NC}"
        exit 1
    fi
else
    echo "✓ $ENV_FILE file already exists"
fi
if [ -f .env ]; then
    echo -e "${YELLOW}⚠ Found .env at the repo root. Docker Compose does not read it; move its values into $ENV_FILE${NC}"
fi

echo -e "${YELLOW}Step 3: Checking .env configuration${NC}"
if grep -q "your-openai-api-key-here" "$ENV_FILE" 2>/dev/null; then
    echo -e "${RED}⚠ Warning: $ENV_FILE still contains placeholder values${NC}"
    echo "Please update the following in $ENV_FILE:"
    echo "  - OPENAI_API_KEY"
    echo "  - ALPHA_VANTAGE_API_KEY"
    echo "  - JWT_SECRET"
    read -p "Press Enter to continue anyway, or Ctrl+C to exit and configure..."
else
    echo "✓ $ENV_FILE appears to be configured"
fi

echo -e "${YELLOW}Step 4: Creating .gitignore entries${NC}"
if ! grep -q "^data/$" .gitignore 2>/dev/null; then
    echo "data/" >> .gitignore
    echo "logs/" >> .gitignore
    echo "✓ Added data/ and logs/ to .gitignore"
else
    echo "✓ .gitignore already configured"
fi

echo -e "${GREEN}=== Setup Complete ===${NC}"
echo ""
echo "Next steps:"
echo "  1. Review and update docker/.env with your API keys (and FRONTEND_URL)"
echo "  2. Start services: docker compose -f docker/compose.yml up -d"
echo "  3. View logs: docker compose -f docker/compose.yml logs -f"
echo "  4. Access frontend: http://localhost:3000"
echo "  5. Access backend API: http://localhost:3000/api"
echo ""
echo "For more information, see docs/DOCKER_DEPLOYMENT.md"

# Made with Bob
