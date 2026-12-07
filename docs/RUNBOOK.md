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

## دستورهای روزمره

| کار | دستور |
|---|---|
| انتشار Production (RC-2) | **فقط** مسیر پین: استخراج bundle → pre-rc2-live snapshot (schema 22) → git archive/stage → **ruff+pytest در stage** → install به چهار مسیر زنده → migrate → `systemctl restart` — بدون checkout/reset؛ جزئیات در `docs/ROLLBACK.md` |
| انتشار عمومی Production | **غیرمجاز برای این RC:** `make deploy ENV=production` و `ops/deploy.sh production` را روی Production اجرا نکنید |
| انتشار staging/drill | `make deploy ENV=staging` یا `ops/deploy.sh drill` |
| بازگشت به نسخه‌ی قبل | از باندل: `APP_REPO=… GUARDS_PY=$PIN_BUNDLE_DIR/production_pin_guards.py bash $PIN_BUNDLE_DIR/rollback.sh <id>` — نه `ops/rollback.sh` داخل APP_REPO؛ فقط `SCHEMA_MIGRATIONS=22`؛ Production با systemctl |
| پشتیبان‌گیری | `make backup` (باندل DB+uploads در `data/backups/asa-<stamp>/`) |
| بازیابی آزمایشی | `ops/restore.sh data/backups/asa-<stamp>` |
| Promote روی Production | **اول توقف دستی سرویس** → بررسی restore آزمایشی → `--promote` → بررسی → **راه‌اندازی دستی سرویس**. Promote روی DB در حال استفاده ممنوع است؛ اسکریپت‌ها stop/start نمی‌کنند. |
| بازیابی روی مسیر زنده | پس از توقف سرویس و بررسی: `ops/restore.sh data/backups/asa-<stamp> <dir> --promote` |
| جزئیات Backup/Restore | `docs/BACKUP-RESTORE.md` |
| تست‌ها | `make test` |
| سنجش گلوگاه | `make loadtest` |

## وقتی چیزی خراب شد

1. **کد پیگیری را از کاربر بگیرید** (در پیام خطا نشان داده می‌شود) و در لاگ‌ها جست‌وجو کنید:
   `grep '<trace_id>' data/staging.log`
2. `curl /api/readyz` — وضعیت پایگاه‌داده و قطع‌کننده را می‌گوید.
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
   فقط `releases/<id>` با `SCHEMA_MIGRATIONS=22` (معمولاً `pre-rc2-live-…`). برای RC-2 به APP_SHA قدیمی RC-1 برنگردید مگر با اثبات سازگاری یا restore DB تأییدشده.

## وقتی درخواست نوبتی به کلینیک نرسید

- پنل، ستون «تحویل نشد» را قرمز نشان می‌دهد.
- دکمه‌ی «ارسال دوباره به کلینیک» روی همان ردیف.
- اطلاعات بیمار از دست نمی‌رود؛ همیشه در پایگاه‌داده هست حتی اگر اطلاع‌رسانی شکست بخورد.
