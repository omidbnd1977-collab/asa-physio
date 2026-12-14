# Runbook — آسا فیزیو

## راه‌اندازی از صفر

```bash
make install                      # نصب وابستگی‌ها
cp .env.example .env.staging      # و پر کردن SECRET_KEY و کانال تحویل
make build                        # ساخت سایت + بسته‌ی public/ با نام‌های اثرانگشت‌دار
make migrate                      # اعمال migrationها
ADMIN_USER=owner ADMIN_PASSWORD='...' python3 -m ops.seed
make serve                        # اجرا روی PORT
```

سایت روی `/` و پنل کارکنان روی `/admin`.

## جداسازی Staging از Production

| | Staging | Production |
|---|---|---|
| مسیر کد | `/srv/asa-staging` | `/opt/asa-physio` |
| سرویس systemd | `asa-physio-staging.service` | `asa-physio.service` |
| پورت | `8081` (فقط `127.0.0.1`) | `8080` |
| دیتابیس / بکاپ / آپلود / PID / لاگ | زیر `/srv/asa-staging/data/…` | زیر `/opt/asa-physio/data/…` |
| Deploy | `ops/deploy.sh staging` (+ CI) | فقط مسیر پین `deploy_production_pin.sh` |
| env | `.env.staging` (روی سرور؛ commit نشود) | `.env.production` |

`ops/staging_isolation.py` قبل از deploy/serve/rollback مربوط به staging جلوی اشاره به درخت Production، پورت `8080`، یا unit تولیدی `asa-physio` را می‌گیرد. الگوی unit: `ops/asa-physio-staging.service.example` با Python داخل `/srv/asa-staging/.venv`.

## Deploy خودکار Staging از GitHub Actions

Job `deploy to staging` در `.github/workflows/ci.yml` فقط روی **push به `main`** و فقط بعد از موفقیت job `check` (`needs: check`) اجرا می‌شود. Production و مسیر پین Production از این job جدا هستند و اینجا deploy نمی‌شوند.

### پیش‌نیاز سرور Staging

- مسیر کد روی سرور فقط: `/srv/asa-staging` (کلون git جدا؛ هرگز WorkingDirectory یا DB سرویس Production).
- فایل env محلی روی سرور: `.env.staging` (از روی `.env.example`؛ با `SECRET_KEY` و کانال تحویل پر شود). این فایل در مخزن commit نمی‌شود.
- در `.env.staging` صریحاً: `APP_ENV=staging`، `PORT=8081`، `BIND_HOST=127.0.0.1`، و مسیرهای نسبی `DB_PATH` / `BACKUP_DIR` / `UPLOAD_DIR` / لاگ‌ها فقط زیر `/srv/asa-staging/data/…`.
- اطلاع‌رسانی/پیامک Staging فقط sink فایل: `NOTIFY_PROVIDER=file`، `SMS_PROVIDER=file`، `SMS_IR_ALLOWED_KINDS=` خالی، `SMS_API_KEY=` و `SMS_SENDER=` خالی. کنترل سه‌لایه: `ops/deploy.sh staging` و `ops/serve.sh` با `check-notify-safe`، و boot اپ (`APP_ENV=staging` در `api.config`) هر provider غیر `file` را رد می‌کند.
- کاربر سیستمی غیر root: `asa-staging`؛ مالکیت کل درخت `/srv/asa-staging` برای همان کاربر.
- venv مستقل: `/srv/asa-staging/.venv` (نه venv درخت Production).
- سرویس: `asa-physio-staging.service` از `ops/asa-physio-staging.service.example` — `EnvironmentFile=/srv/asa-staging/.env.staging` اجباری (بدون `-`)، بدون `Conflicts=` و بدون stop/restart روی `asa-physio.service`.
- اگر CI با SSH به‌صورت root وصل شود: ترتیب اجباری این است — (1) `git fetch`/`git pull` فقط با `sudo -u asa-staging env GIT_TERMINAL_PROMPT=0` (بدون `safe.directory=*` و بدون credential متعلق به root)، (2) سپس همان session با کاربر SSH (معمولاً root) `ops/deploy.sh staging` را اجرا می‌کند، (3) قبل از restart مالکیت `data/`، `releases/` و `.git` به `asa-staging` برمی‌گردد، (4) uvicorn هرگز به‌عنوان root بالا نمی‌آید (systemd یا `sudo -u asa-staging`).
- دسترسی SSH برای کاربر deploy به‌صورت `user@host`، با کلید خصوصی متناظر.
- روی سرور: با `REQUIRE_STAGING_ROOT=1` فقط از `/srv/asa-staging`، سپس:
  `sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch origin main && sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main && ops/deploy.sh staging`

### احراز هویت Git برای کاربر `asa-staging`

مخزن GitHub فعلی `omidbnd1977-collab/asa-physio` **public** است؛ بنابراین اگر `origin` روی سرور به‌صورت HTTPS باشد (`https://github.com/omidbnd1977-collab/asa-physio.git`)، کاربر `asa-staging` برای `fetch`/`pull` به credential نیاز ندارد و نباید از credential متعلق به root استفاده کند.

قبل از اولین Deploy خودکار، روی VPS (دستی، خارج از این agent) بررسی کنید:

```bash
sudo -u asa-staging -H bash -lc 'cd /srv/asa-staging && git remote -v && GIT_TERMINAL_PROMPT=0 git ls-remote --heads origin main'
```

- اگر `origin` از نوع HTTPS به مخزن public باشد و دستور بالا بدون prompt موفق شود → تنظیم درست است.
- اگر `origin` از نوع SSH است (`git@github.com:…`) یا مخزن private شود: یک **Deploy Key فقط‌خواندنی** مخصوص Staging بسازید و فقط در home کاربر `asa-staging` قرار دهید (مثلاً `/home/asa-staging/.ssh/` یا معادل system user)، با `chmod 600`، و `core.sshCommand`/`IdentityFile` فقط برای همان کاربر. از اشتراک‌گذاری کلید root یا `~/.git-credentials` مربوط به root خودداری کنید.
- Token/PAT را هرگز در Git، URLی `origin` داخل مخزن، یا فایل‌های commit‌شده نگذارید. اگر PAT لازم شد، فقط روی سرور با مالکیت `asa-staging` و permission محدود خارج از درخت Git نگه دارید.
- `GIT_TERMINAL_PROMPT=0` در CI باعث fail-closed می‌شود اگر credential موجود نباشد (به‌جای hang روی prompt).

### Secrets در GitHub Environment `staging`

در Settings → Environments → **staging** این secretها لازم‌اند (نام‌ها دقیق):

| Secret | مقدار |
|---|---|
| `STAGING_HOST` | قالب `user@host` (مثلاً `deploy@staging.example.com`) |
| `STAGING_SSH_KEY` | کلید خصوصی SSH کامل (PEM/OpenSSH)؛ در workflow با permission `600` روی دیسک نوشته می‌شود |
| `STAGING_KNOWN_HOSTS` | یک یا چند خط `known_hosts` معتبر برای همان host (الگوی استاندارد OpenSSH) |

اگر هر کدام خالی باشد، job **fail** می‌شود و به deploy نمایشی برنمی‌گردد. Host key با `StrictHostKeyChecking=yes` و `UserKnownHostsFile` از روی `STAGING_KNOWN_HOSTS` چک می‌شود؛ `ssh-keyscan` بدون اعتبارسنجی مستقل استفاده نمی‌شود و secretها در لاگ چاپ نمی‌شوند.

### آنچه روی سرور اجرا می‌شود

```bash
cd /srv/asa-staging
export REQUIRE_STAGING_ROOT=1
sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git fetch origin main
sudo -u asa-staging env GIT_TERMINAL_PROMPT=0 git pull --ff-only origin main
ops/deploy.sh staging
```

خروجی و کد خروج این دستورها به همان step در Actions منتقل می‌شوند.

## دستورهای روزمره

| کار | دستور |
|---|---|
| انتشار Production (RC-4) | **فقط** مسیر پین: استخراج bundle → pre-rc3-live snapshot (schema 23 یا 24) → git archive/stage (تا 0024 + admin_patient_registered) → **ruff+pytest در stage** → install به چهار مسیر زنده → migrate → `systemctl restart` — بدون checkout/reset؛ جزئیات در `docs/ROLLBACK.md` |
| انتشار عمومی Production | **غیرمجاز برای این RC:** `make deploy ENV=production` و `ops/deploy.sh production` را روی Production اجرا نکنید |
| انتشار staging/drill | `make deploy ENV=staging` یا `ops/deploy.sh drill` |
| Deploy خودکار Staging (CI) | بعد از سبز شدن job `check` روی push به `main`، job `deploy to staging` با SSH واقعی فقط به `/srv/asa-staging` می‌رود |
| بازگشت به نسخه‌ی قبل | از باندل: `APP_REPO=… GUARDS_PY=$PIN_BUNDLE_DIR/production_pin_guards.py bash $PIN_BUNDLE_DIR/rollback.sh <id>` — نه `ops/rollback.sh` داخل APP_REPO؛ `EXPECTED_SCHEMA` برابر marker همان release (۲۳ برای pre-rc3-live پس از RC-3، ۲۴ برای release RC-4)؛ Production با systemctl |
| پشتیبان‌گیری | `make backup` (باندل DB+uploads در `data/backups/asa-<stamp>/`) |
| بازیابی آزمایشی | `ops/restore.sh data/backups/asa-<stamp>` |
| Promote روی Production | **اول توقف دستی سرویس** → بررسی restore آزمایشی → `--promote` → بررسی → **راه‌اندازی دستی سرویس**. Promote روی DB در حال استفاده ممنوع است؛ اسکریپت‌ها stop/start نمی‌کنند. |
| بازیابی روی مسیر زنده | پس از توقف سرویس و بررسی: `ops/restore.sh data/backups/asa-<stamp> <dir> --promote` |
| جزئیات Backup/Restore | `docs/BACKUP-RESTORE.md` |
| تست‌ها | `make test` |
| سنجش گلوگاه | `make loadtest` |

## Health و Ready (Staging و Production)

هر دو endpoint بدون auth هستند؛ روی Staging فقط از loopback (`127.0.0.1:8081`) صدا بزنید.

| Endpoint | معنی | موفق | ناموفق |
|---|---|---|---|
| `GET /api/healthz` | فرآیند زنده است (بدون وابستگی به DB) | HTTP 200 و `"ok": true` | اتصال رد شود / سرویس پایین |
| `GET /api/readyz` | DB خوانده می‌شود + وضعیت breaker + `notify_provider` | HTTP 200 و `"ok": true` و `db.ok=true` | HTTP 503 یا `db.ok=false` |

نمونهٔ تست Staging روی VPS (پس از start تأییدشدهٔ unit؛ این agent سرویس را start نمی‌کند):

```bash
curl -fsS http://127.0.0.1:8081/api/healthz
curl -fsS http://127.0.0.1:8081/api/readyz
# انتظار: healthz → ok/version/env=staging
# انتظار: readyz → ok، db.migrations برابر SCHEMA مورد انتظار، notify_provider=file
```

Production معادل همان مسیرها روی `127.0.0.1:8080` است. Deploy Staging پس از restart، `readyz` را روی `PORT` همان env چک می‌کند.

## وقتی چیزی خراب شد

1. **کد پیگیری را از کاربر بگیرید** (در پیام خطا نشان داده می‌شود) و در لاگ‌ها جست‌وجو کنید:
   `grep '<trace_id>' data/staging.log`
2. `curl /api/readyz` — وضعیت پایگاه‌داده و قطع‌کننده را می‌گوید (جزئیات بالا).
3. `data/alerts.log` — هر خطای مدیریت‌نشده با همان کد پیگیری اینجاست.
4. اگر قطع‌کننده باز مانده: پنل → وضعیت سامانه → «بستن قطع‌کننده».
5. اگر انتشار اخیر مقصر است، از **باندل خارجی** برگردید (نه `APP_REPO/ops/rollback.sh`):
   ```bash
   ENVNAME=production EXPECTED_SCHEMA=22 FORBID_GIT_SHA= \
   APP_REPO=/opt/asa-physio \
   GUARDS_PY=/opt/asa-physio-pin-bundle/production_pin_guards.py \
   REQUIRE_BUNDLE_GUARDS=1 \
     bash /opt/asa-physio-pin-bundle/rollback.sh <id>
   ```
   معمولاً `pre-rc3-live-…` با `SCHEMA_MIGRATIONS=23`، یا release RC-4 با `EXPECTED_SCHEMA=24`. به APP_SHA قدیمی RC-1 برنگردید مگر با اثبات سازگاری یا restore DB تأییدشده.

## وقتی درخواست نوبتی به کلینیک نرسید

- پنل، ستون «تحویل نشد» را قرمز نشان می‌دهد.
- دکمه‌ی «ارسال دوباره به کلینیک» روی همان ردیف.
- اطلاعات بیمار از دست نمی‌رود؛ همیشه در پایگاه‌داده هست حتی اگر اطلاع‌رسانی شکست بخورد.
