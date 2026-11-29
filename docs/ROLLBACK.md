# لایه ۰۵ — انتشار و مسیر بازگشت

## انتشار
```bash
make deploy ENV=production      # یا: ops/deploy.sh production
```
هفت مرحله، همه‌شان خودکار: preflight → lint و تست → **پشتیبان‌گیری قبل از هر تغییر**
→ ساخت استاتیک اثرانگشت‌دار → migration رو به جلو → ثبت release → restart و بررسی سلامت.
اگر `/api/readyz` بعد از restart سبز نشود، اسکریپت با خطا تمام می‌شود و به شما
می‌گوید `ops/rollback.sh` بزنید.

### انتشار پین‌شده RC-1 روی Production (`39bfa4d3`)

اگر روی VPS `git show 39bfa4d3` خطای `bad object` داد، یعنی clone سرور هنوز
objectهای `origin/main` را ندارد — مشکل Remote عمومی نیست:

```bash
cd /opt/asa-physio
git fetch origin main
git cat-file -t 39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635   # باید: commit
git checkout --detach 39bfa4d3ca4f9ab62086f66e4f5f6cd619af3635
CONFIRM_PRODUCTION=YES make deploy-production-pin
```

اسکریپت `ops/deploy_production_pin.sh` خودش checkout/`reset --hard` نمی‌کند؛ اگر
`HEAD` دقیقاً آن SHA نباشد یا working tree کثیف باشد متوقف می‌شود. فقط migrationهای
`0018` و `0019` را می‌پذیرد، backup را با `integrity_check` و شمارش رکوردها تأیید
می‌کند، و سرویس را با `systemctl restart asa-physio` بالا می‌آورد تا overrideهای
`SMS_PROVIDER=webhook` / `REMINDER_BACKGROUND=0` در unit حفظ شوند. Restore دیتابیس
جزو rollback خودکار نیست و مجوز جدا می‌خواهد.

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
