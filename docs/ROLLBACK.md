# لایه ۰۵ — انتشار و مسیر بازگشت

## انتشار Production برای RC-2 (مسیر مجاز فعلی)

برای RC-2 (catch-up اسکیمای SMS تا migration `0022`، **بدون** `0023` مدارک مراجعه)، مسیرهای عمومی زیر **غیرمجاز** هستند و نباید روی Production اجرا شوند:

- `make deploy ENV=production`
- `ops/deploy.sh production`

آن مسیرها migration نامحدود، prune روی `releases/`، و فرض‌های SMS/systemd ناسازگار با پین دارند.
Staging/drill همچنان می‌تواند از `ops/deploy.sh` استفاده کند؛ Production این RC فقط از مسیر پین زیر.

### جداسازی APP_SHA و SCRIPT_SHA (الگوی امن RC-1، مقادیر RC-2)

- **کد برنامه (APP_SHA):** دقیقاً `7db56b68d74a330650bb1fad7c03dfccfaae2c16`  
  (شامل migrationهای `0020`…`0022`؛ **فاقد** `0023_appointment_documents.sql`؛ tip فعلی `main` پس از جمعهٔ بسته‌شدهٔ هفتگی)
- **ابزار Deploy (SCRIPT_SHA):** commit tooling پین RC-2 که `ops/deploy_production_pin.sh` را با allowlist `0018…0022` و `EXPECTED_MIG_COUNT=22` و `REQUIRED_SHA` برابر همین APP_SHA دارد. باید **descendant** از APP_SHA باشد.
- پین اسکریپت هر migration خارج از allowlist (از جمله `0023` اگر در tree ظاهر شود) را fail-closed رد می‌کند.

اگر `git show 7db56b68` روی VPS خطای `bad object` داد، فقط objectها را بیاورید (**بدون** checkout/reset/clean/pull روی tree زنده):

```bash
cd /opt/asa-physio
git fetch origin main
# و/یا fetch commit tooling پین RC-2 اگر هنوز روی main نیست
git cat-file -t 7db56b68d74a330650bb1fad7c03dfccfaae2c16
git cat-file -t <SCRIPT_SHA>
```

سپس **بدون عوض کردن HEAD با checkout**:

```bash
# 1) استخراج ابزار Deploy از SCRIPT_SHA — HEAD اپ عوض نمی‌شود
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<rc2-pin-tooling-commit>
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

# 2) Deploy را از bundle بیرونی اجرا کنید (git archive → stage → verify → install)
CONFIRM_PRODUCTION=YES \
APP_REPO=/opt/asa-physio \
SCRIPT_SOURCE_SHA="$SCRIPT_SHA" \
  bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
```

### نصب زنده (systemd WorkingDirectory)

`asa-physio.service` از `WorkingDirectory=/opt/asa-physio` و `uvicorn api.main:app` اجرا می‌شود. پین RC-2:

1. **Snapshot اولیه (قبل از هر جایگزینی):** از چهار مسیر زنده `api/`، `migrations/`، `public/`، `build_static.py` یک `releases/pre-rc2-live-<stamp>-<head>/` می‌سازد با `SCHEMA_MIGRATIONS=22`، `GIT_SHA`/`HEAD_SHA` واقعی، و `DIRTY_COUNT`/`DIRTY_STATUS` — بدون تغییر فایل زنده. این همان **initial rollback target** است (حتی اگر Release قدیمی `…-39bfa4d` فاقد marker باشد).
2. payload را از `APP_SHA` با `git archive` در `data/.pin-stage-<id>/` می‌سازد (بدون `git checkout`).
3. `public/` را داخل stage می‌سازد و checksum migrationهای `0018`…`0022` را ثابت می‌کند.
4. **`ruff` + `pytest` فقط داخل stage** اجرا می‌شوند؛ تا موفقیت آن‌ها هیچ مسیر زنده‌ای جایگزین نمی‌شود. شکست stage → abort بدون نصب.
5. snapshot RC-2 را در `releases/<id>/` می‌نویسد (`SCHEMA_MIGRATIONS=22`).
6. مسیرهای زنده + فایل‌های واقعیِ خارج از payload را صریحاً در `data/local-preserve-<id>/` نگه می‌دارد (`__pycache__`/`*.pyc` در verify نادیده؛ فایل ناشناخته بی‌صدا حذف نمی‌شود).
7. فقط این‌ها را در مسیر اصلی نصب می‌کند: `api/`، `migrations/`، `public/`، `build_static.py`.
8. پس از `verify-live-install`: migrate allowlist → **فقط** `systemctl restart asa-physio` →
   `wait-live-health` (حداکثر ۴۰ تلاش × ۰.۵s برای `readyz` + migrations + `healthz` + `/booking`).
9. شکست هر مرحلهٔ پس از شروع نصب → rollback کد به `pre-rc2-live-…` (بدون DB restore).
   اگر نصب rollback موفق باشد ولی health بعد از restart timeout شود، پیام جدا
   (`exit=10`) است و نباید با شکست نصب اشتباه گرفته شود.

`data/` (جز backup/preserve/stage)، `.env*`، backupها و سایر فایل‌های بیرون از چهار مسیر نصب دست‌نخورده می‌مانند؛ `git reset/clean/checkout/pull` اجرا نمی‌شود.

اسکریپت Deploy با `git hash-object` ثابت می‌کند فایل‌های باندل
(`deploy_production_pin.sh` + `production_pin_guards.py` + `rollback.sh`) همان blobهای
`SCRIPT_SOURCE_SHA` هستند. Rollback خودکار/دستی Production باید از همین باندل باشد، نه از
`/opt/asa-physio/ops/rollback.sh` (که ممکن است ابزار APP_SHA/RC-1 باشد). قبل از هر تغییر،
SHAی HEAD، تعداد مسیرهای dirty، و وضعیت سرویس `asa-physio` ثبت می‌شود.

**دو سطح جدا برای SMS/notify (fail-closed):**

1. **سرویس live (systemd + EnvironmentFile)** — `assert-sms` /
   `assert_live_service_settings`: باید
   `SMS_PROVIDER=smsir`، `REMINDER_BACKGROUND=1`، و
   `NOTIFY_PROVIDER` ∈ `{webhook, smsir}` باشد (`file` و `telegram` رد می‌شوند).
   Deploy پین این مقادیر parent/systemd را عوض نمی‌کند.
   خواندن تنظیمات فقط‌خواندنی است (در صورت نیاز `sudo -n cat`؛ بدون
   `chmod`/`chown` و بدون نمایش Secret).
2. **فرزند migrate** — فقط overlay موقتی روی subprocess:
   `NOTIFY_PROVIDER=webhook`، `SMS_PROVIDER=webhook`، `REMINDER_BACKGROUND=0`
   (`PIN_MIGRATE_SAFE_ENV`). هرگز به unit یا `.env` نوشته نمی‌شود.

Restore DB بدون مجوز جدا انجام نمی‌شود.

### RC-1 (تاریخی)

پین قبلی APP_SHA=`39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635` با allowlist فقط `0018,0019` و
`EXPECTED_MIG_COUNT=19` بود. برای انتشار جدید از RC-2 استفاده کنید؛ دستورهای RC-1 را
دوباره روی Production اجرا نکنید مگر برای بازیابی اضطراری با طرح جدا.

## بازگشت کد پس از RC-2

از **باندل خارجی SCRIPT_SHA** استفاده کنید (نه `ops/rollback.sh` داخل APP_REPO):

```bash
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<rc2-pin-tooling-commit>   # e.g. tip of PR #55

# اگر باندل را ندارید، دوباره extract کنید (HEAD اپ عوض نمی‌شود):
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

ENVNAME=production EXPECTED_SCHEMA=22 FORBID_GIT_SHA= \
APP_REPO="$APP_REPO" \
GUARDS_PY="$PIN_BUNDLE_DIR/production_pin_guards.py" \
REQUIRE_BUNDLE_GUARDS=1 \
  bash "$PIN_BUNDLE_DIR/rollback.sh" <release-id>
# معمولاً: pre-rc2-live-<stamp>-<head> که پین قبل از نصب ساخته است
```

روی Production، rollback باندل:

- با `APP_REPO` و `GUARDS_PY` صریح روی `/opt/asa-physio` کار می‌کند
- مسیرهای زنده را قبل از جایگزینی در `data/local-preserve-rollback-<stamp>/` نگه می‌دارد
- `api/` + `migrations/` + `public/` + `build_static.py` را از `releases/<id>/` نصب می‌کند
- با `systemctl restart asa-physio` ری‌استارت می‌کند (نه `ops/serve.sh`)
- فقط releaseهایی با `SCHEMA_MIGRATIONS=22` را می‌پذیرد (برای pre-rc2-live معمولاً `FORBID_GIT_SHA=` خالی)
- اگر `readyz`/`healthz` بعد از rollback شکست بخورد، اسکریپت با خطا خارج می‌شود (DB restore نمی‌شود)
- دیتابیس را restore نمی‌کند

`CURRENT_RELEASE` نسخه‌ی فعال را دارد. مسیر پین Releaseهای قدیمی را prune نمی‌کند.

Break-glass (فقط با تأیید صریح): `FORCE_INCOMPATIBLE_ROLLBACK=YES` گارد schema/GIT_SHA را رد می‌کند.

### سازگاری rollback (مهم)

- بازگشت کد، **migration را برنمی‌گرداند**. بعد از اعمال `0020`…`0022`، اسکیما روی ۲۲ می‌ماند.
- **Rollback امن مفروض:** فقط به یک `releases/<id>` با `SCHEMA_MIGRATIONS=22` (نسل RC-2).
- **Rollback به کد RC-1 (`39bfa4d3…`) پس از migrateهای RC-2 امن فرض نمی‌شود** مگر با اثبات سازگاری جدا. بدون آن اثبات، فقط restore DB از backup پیش از migrate با مجوز جدا مجاز است.
- اگر `readyz` بعد از restart شکست خورد: پین با `bash $PIN_BUNDLE_DIR/rollback.sh` به `pre-rc2-live-…` برمی‌گردد؛ اگر خود rollback یا health بعد از آن شکست بخورد، deploy با خطا می‌ایستد (بدون DB restore). دستور دستی همان باندل بالاست.

## این مسیر واقعاً استفاده شده است

تمرین ۲۰۲۶/۱۰/۰۱، محیط drill روی پورت ۸۰۹۹:

```
# release 3 با یک رگرسیون عمدی منتشر شد
$ ops/deploy.sh drill
✔ deployed 20261001T070751Z-e4b85ba to drill
$ curl /api/healthz
{"marker":"RELEASE-3-REGRESSION","ok":true,"version":"1.1.0-BAD",...}   ← رگرسیون روی هواست

# بازگشت
$ ENVNAME=drill ops/rollback.sh
rolling back: 20261001T070751Z-e4b85ba -> 20261001T070724Z-4f924e8
started drill on :8099 pid=10477
✔ rolled back to 20261001T070724Z-4f924e8
rollback took 3050 ms

$ curl /api/healthz
{"ok":true,"version":"1.1.0-BAD",...}                                   ← رگرسیون رفت
$ grep -c RELEASE-3 api/main.py
0
```

| سنجه | مقدار |
|---|---|
| **زمان بازگشت اندازه‌گیری‌شده** | **۳٫۰۵ ثانیه** |
| تأیید | رشته‌ی رگرسیون هم از پاسخ API و هم از کد روی دیسک حذف شد |
| داده‌ی از دست رفته | صفر — بازگشت فقط کد را برمی‌گرداند، نه پایگاه‌داده را |

## نکته‌ی مهم درباره‌ی migrationها
بازگشت کد، **migration را برنمی‌گرداند**. چون migrationها فقط رو به جلو هستند،
هر تغییر اسکیما باید با نسخه‌ی قبلی کد هم سازگار باشد (افزودن ستون nullable،
نه حذف یا تغییر نام). اگر مجبور به تغییر شکستنی شدید، آن را به دو انتشار بشکنید:
۱) ستون جدید را اضافه و پر کنید، ۲) در انتشار بعدی ستون قدیمی را حذف کنید.

## یک چیزی که این تمرین پیدا کرد
اولین اجرای `ops/deploy.sh` شکست خورد، چون تست‌ها `DB_PATH` را از محیط انتشار
به ارث می‌بردند و می‌توانستند پایگاه‌داده‌ی واقعی را پاک کنند. برطرف شد
(کامیت `4f924e8`): `tests/conftest.py` حالا محیط را **تحمیل** می‌کند نه پیشنهاد،
`ops/deploy.sh` تست‌ها را با `env -u` اجرا می‌کند، و
`test_suite_cannot_touch_a_real_db` نگهبان آن است.
