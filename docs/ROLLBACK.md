# لایه ۰۵ — انتشار و مسیر بازگشت

## انتشار
```bash
make deploy ENV=production      # یا: ops/deploy.sh production
```
هفت مرحله، همه‌شان خودکار: preflight → lint و تست → **پشتیبان‌گیری قبل از هر تغییر**
→ ساخت استاتیک اثرانگشت‌دار → migration رو به جلو → ثبت release → restart و بررسی سلامت.
اگر `/api/readyz` بعد از restart سبز نشود، اسکریپت با خطا تمام می‌شود و به شما
می‌گوید `ops/rollback.sh` بزنید.

### انتشار پین‌شده RC-1 روی Production (جداسازی APP_SHA و SCRIPT_SHA)

- **کد برنامه:** دقیقاً `39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635`
- **ابزار Deploy:** از commit اصلاحی (مثلاً `f702119…` یا فرزندش که `ops/deploy_production_pin.sh` را دارد) با `git show` به پوشهٔ **خارج از** tree اپ استخراج می‌شود.

اگر `git show 39bfa4d3` روی VPS خطای `bad object` داد، اول objectها را بیاورید:

```bash
cd /opt/asa-physio
git fetch origin main
# و/یا fetch commit اصلاحی Deploy اگر هنوز روی main نیست
git cat-file -t 39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635
git cat-file -t <SCRIPT_SHA>
```

سپس **بدون مخلوط کردن treeها**:

```bash
# 1) استخراج ابزار Deploy از SCRIPT_SHA — HEAD اپ عوض نمی‌شود
export APP_REPO=/opt/asa-physio
export PIN_BUNDLE_DIR=/opt/asa-physio-pin-bundle
export SCRIPT_SHA=<commit-containing-deploy_production_pin.sh>
git -C "$APP_REPO" show "$SCRIPT_SHA:ops/extract_production_pin_bundle.sh" \
  | APP_REPO="$APP_REPO" PIN_BUNDLE_DIR="$PIN_BUNDLE_DIR" SCRIPT_SHA="$SCRIPT_SHA" bash

# 2) tree اپ را روی APP_SHA بگذارید (نه reset --hard؛ checkout detached کافی است)
git -C "$APP_REPO" checkout --detach 39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635

# 3) Deploy را از bundle بیرونی اجرا کنید
CONFIRM_PRODUCTION=YES \
APP_REPO=/opt/asa-physio \
SCRIPT_SOURCE_SHA="$SCRIPT_SHA" \
  bash /opt/asa-physio-pin-bundle/deploy_production_pin.sh
```

اسکریپت Deploy با `git hash-object` ثابت می‌کند فایل در حال اجرا همان blobِ
`SCRIPT_SOURCE_SHA:ops/deploy_production_pin.sh` است، و `HEAD` اپ باید دقیقاً
`39bfa4d3…` و working tree تمیز باشد. فقط migrationهای `0018`/`0019`، backup تأییدشده،
و `systemctl restart asa-physio` (حفظ webhook / `REMINDER_BACKGROUND=0`). Restore DB
بدون مجوز جدا انجام نمی‌شود.

## بازگشت
```bash
make rollback                   # به نسخه‌ی قبلی
ops/rollback.sh <release-id>    # به یک نسخه‌ی مشخص
```
پنج release آخر در `releases/` نگه داشته می‌شوند. `CURRENT_RELEASE` نسخه‌ی فعال را دارد.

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
