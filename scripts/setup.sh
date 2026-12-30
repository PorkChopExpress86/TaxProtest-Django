#!/bin/bash
# setup.sh - Set up TaxProtest-Django for development. To set up a server, see
# "First-time deployment" in docs/guides/DEPLOYMENT.md.

# Color codes
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m' # No Color

# How often, and how many seconds apart, to ask whether the migrations have run.
readonly MIGRATION_CHECKS=60
readonly MIGRATION_CHECK_SECONDS=5

die() {
    echo -e "${RED}Error: $1${NC}" >&2
    exit 1
}

echo -e "${GREEN}===============================================${NC}"
echo -e "${GREEN}   TaxProtest-Django - Development Setup       ${NC}"
echo -e "${GREEN}===============================================${NC}"

# Check for Docker
command -v docker &> /dev/null || die "Docker is not installed."

# On Windows, Python is "python", and "python3" can be a Microsoft Store link that only prints a message.
PYTHON=python3
if ! python3 -c "" &> /dev/null; then
    PYTHON=python
    python -c 'import sys; sys.exit(sys.version_info < (3,))' &> /dev/null ||
        die "Neither python3 nor python runs Python 3. Install Python 3, or add it to PATH."
fi

# Create .env, or fill any generated secret it is missing
"$PYTHON" scripts/env_setup.py || exit 1

echo -e "\n${YELLOW}Building and starting Docker containers...${NC}"
docker compose up -d --build || die "the containers did not start; see the messages above."

# scripts/entrypoint.sh runs the migrations in the web, worker and beat containers, one container
# after another. So only wait for them here.
echo -e "\n${YELLOW}Waiting for the containers to run the database migrations...${NC}"
checks=0
# Without a terminal or stdin of its own, or the check would take the answer to the question below.
until docker compose exec -T web python manage.py migrate --check < /dev/null &> /dev/null; do
    checks=$((checks + 1))
    ((checks < MIGRATION_CHECKS)) ||
        die "the database migrations have not finished; see: docker compose logs web"
    sleep "$MIGRATION_CHECK_SECONDS"
done

# Create Superuser (interactive check)
echo -e "\n${YELLOW}Would you like to create a superuser? (y/n)${NC}"
read -t 10 -n 1 -r REPLY
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    docker compose exec web python manage.py createsuperuser ||
        echo -e "${RED}No superuser was created. To try again: docker compose exec web python manage.py createsuperuser${NC}" >&2
fi

echo -e "\n${GREEN}===============================================${NC}"
echo -e "${GREEN}           SETUP COMPLETE! 🎉                  ${NC}"
echo -e "${GREEN}===============================================${NC}"
echo -e "Access the application at: http://localhost:8020"
echo -e "${YELLOW}On an empty database the site answers only once the first Harris import has ended.${NC}"
echo -e "${YELLOW}Follow it with: docker compose logs -f web${NC}"
echo -e "${YELLOW}After that import, search finds no homes until a superuser approves and applies it: see \"Data imports\" in README.md.${NC}"
echo -e "${YELLOW}If that import failed, see \"Import Issues\" in docs/guides/SETUP.md.${NC}"
