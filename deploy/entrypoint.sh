#!/bin/sh
# Run once per deploy (release phase): migrations + idempotent plan seeding.
set -e
python manage.py migrate --noinput
python manage.py seed_plans
