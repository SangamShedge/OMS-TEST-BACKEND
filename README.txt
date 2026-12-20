# Local venv vs Docker Commands

The main commands you normally use locally inside your venv are:

| Purpose           | Local / venv command                  | Docker equivalent                                                 |
|---------          |----------------------                 |--------------------                                               |
| Run server        | `python manage.py runserver`          | `docker compose up -d`                                            |
| Install package   | `pip install package_name`            | See note below                                                    |
| Make migrations   | `python manage.py makemigrations`     | `docker compose exec backend python manage.py makemigrations`     |
| Migrate           | `python manage.py migrate`            | `docker compose exec backend python manage.py migrate`            |
| Create app        | `python manage.py startapp app_name`  | `docker compose exec backend python manage.py startapp app_name`  |
| Create superuser  | `python manage.py createsuperuser`    | `docker compose exec backend python manage.py createsuperuser`    |
| Django shell      | `python manage.py shell`              | `docker compose exec backend python manage.py shell`              |

---


### Install package ###

1. Add the package to requirements.txt:
celery==5.6.3

2. Rebuild and start Docker:
docker compose up --build -d






## Will local venv changes reflect in Docker?

### Code/files: **YES**.

Because you have:

```yaml
volumes:
  - .:/app
if you run locally:

bash
python manage.py startapp notifications
it creates files in your project:

text
apps/
└── notifications/
Those files are visible to Docker immediately because they're actual project files.

Same for:

models.py

views.py

serializers.py

migrations/

Installed Python packages: NO
If your venv is activated and you run:

bash
pip install celery
that installs Celery into:

text
venv
└── site-packages
    └── celery
It does not install Celery inside your Docker image/container.

You need to update:

bash
pip freeze > requirements.txt
and then rebuild Docker:

bash
docker compose up --build -d
Then Docker executes:

dockerfile
RUN pip install --no-cache-dir -r requirements.txt
and Celery becomes installed in the Docker image.

So remember:
text
Change Python/Django code
        ↓
Docker sees it automatically ✅

Create files/apps/migrations
        ↓
Docker sees them automatically ✅

pip install in local venv
        ↓
Docker DOES NOT see package ❌
        ↓
pip freeze > requirements.txt
        ↓
docker compose up --build -d
        ↓
Docker now has package ✅





# 1. Validate the Compose configuration
docker compose config

# 2. Build the Django image
docker compose build

# 3. Run Django migrations against your existing database
docker compose run --rm web python manage.py migrate

# 4. Start all services
docker compose up -d

# 5. Check container status
docker compose ps

# 6. View application logs
docker compose logs -f web celery_worker celery_beat

# 7. Verify that Celery and attendance scheduling work

docker compose exec celery_worker celery -A config inspect ping
docker compose logs --tail=100 celery_beat
docker compose logs --tail=100 celery_worker

Task	                                Command
Start everything	                docker compose up -d
Stop everything	                        docker compose down
Rebuild after dependency changes	docker compose up --build -d
View all logs	                        docker compose logs -f
Restart Django	                        docker compose restart web
Open Django shell	                docker compose exec web python manage.py shell
Run migrations	                        docker compose exec web python manage.py migrate
Check container status	                docker compose ps






Terminal	Command (in backend, venv active)
1. Django	python manage.py runserver
2. Celery worker	celery -A config worker -l info --pool=solo
3. Celery Beat	celery -A config beat -l info



>> mkdir app\reports 
>> python manage.py startapp reports app\reports  



Updating the live repo folder (C:\MAIN\My-Office-HRMs). Put sync_to_live.py in D:\S_Projects\Backend_Pr\project_management first, if it isn't there yet. Then, from the same project folder you cd ..'d into:

python sync_to_live.py
python sync_to_live.py --apply
cd /d C:\MAIN\My-Office-HRMs
git status
git add .
git commit -m "update backend: batch 52"
git push



python manage.py renumber_location_master --apply
# renumbers the 4 location tables: state_master, district_master, taluka_master, pincode_office. Adding --all also renumbers tax_rules, statutory_rate_configs and statutory_slabs.

Preview the renumber (changes nothing):
python manage.py renumber_location_master --all
Renumber:
python manage.py renumber_location_master --all --apply


celery -A config worker -l info --pool=solo
celery -A config beat -l info


wsl
sudo service redis-server start
redis-cli ping   # should now return PONG
sudo service redis-server status


python manage.py seed_org_access --update-defaults

SECRET_KEY                      python -c "import secrets; print(secrets.token_urlsafe(50))"
DISBURSEMENTS_ENCRYPTION_KEY    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

set TEST_BATCHES=
python manage.py shell -c "exec(open('scripts/run_all_tests.py').read())"
python manage.py shell -c "exec(open('scripts/test_batch1.py').read())"


git add .
git commit -m "first commit"
git push -u origin main