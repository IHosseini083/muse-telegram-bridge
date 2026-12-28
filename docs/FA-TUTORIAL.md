# راهنمای کامل صفر تا صد پل Muse ↔ Telegram (فارسی)

این راهنما برای کاربر غیرفنی نوشته شده است تا بتواند پل خصوصی و تک‌کاربره (فقط مالک) بین **Muse** و **ربات تلگرام شخصی خود** را از صفر راه‌اندازی، استفاده، به‌روزرسانی، عیب‌یابی و در صورت نیاز به‌طور کامل متوقف یا حذف کند.

> **یادآوری مهم:** این یک پل **غیررسمی و ساخته‌شده توسط جامعه کاربری** است و هیچ پشتیبانی رسمی از طرف Meta/Muse یا تلگرام ندارد. تمام شناسه‌های این راهنما جای‌نگهدار (`<...>`) هستند — همیشه مقادیر خودت را جایگزین کن.

---

## ۰. قبل از شروع این ۴ محدودیت واقعی را بدان

1. **وقتی Muse خوابیده است، پاسخی نمی‌آید:** اگر ماشین Muse در حالت خواب یا غیرفعال باشد، ربات تا لحظه‌ی بیدار شدن Muse پاسخی نمی‌دهد. تلگرام پیام‌های خوانده‌نشده را حدود **۲۴ ساعت** نگه می‌دارد و بعد از بیداری پردازش می‌شوند.
2. **مصرف سهمیه Muse:** پیام‌های عادی که ایجنت Muse را بیدار کنند از سهمیه Muse تو کم می‌کنند. دستورهای محلی (مثل `/status`، `/menu`، `/help`، `/settings`، `/doctor`، `/backup`، `/update`، `/remind` و `/cancel`) بدون بیدار کردن ایجنت و با **صفر توکن** اجرا می‌شوند.
3. **تأییدهای حساس فقط داخل اپ Muse:** کارت‌های اجازه (Allow)، پرداخت و ورود به حساب‌ها **هرگز از داخل تلگرام** تأیید نمی‌شوند؛ این یک مرز امنیتی خود Muse است.
4. **ورودی صوتی به‌صورت پیش‌فرض قفل است:** تا زمانی که خودت آن را با `/voice on` باز نکنی، ویس/صدا پردازش نمی‌شود.

---

## ۱. ساخت ربات در تلگرام با `@BotFather`

1. در تلگرام به **`@BotFather`** پیام بده و دستور `/newbot` را بفرست.
2. یک **نام نمایشی** دلخواه برای ربات انتخاب کن (مثلاً `My Muse Bridge`).
3. یک **یوزرنیم یکتا** انتخاب کن که حتماً با `bot` تمام شود (مثلاً `<YOUR_BOT>`).
4. `@BotFather` یک **توکن ربات** به تو می‌دهد.
   - **قانون طلایی امنیت:** این توکن را **هرگز داخل چت** (نه چت Muse، نه هیچ گروهی، نه فایل گیت) پیست نکن! آن را فقط زمانی وارد کن که Muse فرم امن ذخیره اعتبارنامه (**Secure Vault / `dynamic_credentials`**) را باز کند.
   - اگر روزی شک کردی توکن لو رفته است، بلافاصله در `@BotFather` دستور `/revoke` را بزن تا توکن قبلی باطل شود.

---

## ۲. پیدا کردن شناسه عددی تلگرام (`Owner ID`)

این پل طوری طراحی شده که **فقط به شناسه عددی خودت** پاسخ می‌دهد و برای بقیه‌ی افراد هیچ API call و هیچ جوابی ارسال نمی‌کند.

1. در تلگرام به `@userinfobot` (یا `@RawDataBot`) پیام بده.
2. مقدار عددی مقابل `Id` را کپی کن. در این راهنما به جای آن از `<YOUR_NUMERIC_ID>` استفاده می‌کنیم.
   - توجه: شناسه عددی با `@username` فرق دارد. حتماً **عدد** را بردار.

---

## ۳. نصب آسان از طریق پرامپت آماده در Muse

مقادیر زیر را در متن پایین جایگزین کن و کل بلوک را در چت Muse بفرست:

- `<REPO_URL>` ← آدرس ریپوزیتوری (مثلاً `https://github.com/<OWNER>/<REPO>`)
- `<YOUR_NUMERIC_ID>` ← عدد شناسه تلگرام خودت
- `<TIMEZONE>` ← منطقه‌ی زمانی IANA خودت (مثلاً `Asia/Tehran` یا `Europe/Berlin` یا `Europe/Istanbul`)

```text
Set up my private, owner-only Muse ↔ Telegram bridge from this repository: <REPO_URL>

My settings:
- Owner Telegram user ID: <YOUR_NUMERIC_ID>
- Timezone: <TIMEZONE>
- Voice input: locked by default (if you want voice enabled, change this line to "unlock voice input")

Instructions:
1. Clone or read this repository and read `MUSE_TELEGRAM_BRIDGE_PROMPT.md` fully. Use this repository's codebase (`telegram_bridge/`, `bin/`, `hooks/`, `tests/`) instead of rewriting from scratch.
2. Collect my Telegram bot token EXCLUSIVELY via Muse's secure credential form (`custom.telegram-bot` / `dynamic_credentials`, host `api.telegram.org`, placement `url_path_segment:/bot{}`). Never ask for the token in chat, never echo it, and never write it to disk or git.
3. Install the code under `~/workspace/custom-connectors/custom.telegram-bot/` and keep runtime state under `~/hooks/state/telegram/` (`chmod 700`).
4. Write my personal non-secret settings ONLY to the gitignored local file `~/hooks/state/telegram/config.local.json` (`chmod 600`): `owner_id`, `bot_username`, `bot_id`, `timezone`, `state_dir`. Never commit personal IDs or handles to git.
5. Run `python3 bin/tg.py get-me` and `python3 bin/tg.py set-profile` to register localized bot commands (`fa`, `en`, default), then start the single listener with `bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh`.
6. Install and enable the `telegram-inbox` hook from `hooks/telegram-inbox.sh`.
7. Verify with `python3 scripts/check_no_pii.py`, `python3 tests/test_listener.py`, and `bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh`.
8. After I press Start in my bot, send a test message and report real command outputs honestly.
```

---

## ۴. توکن و تنظیمات محلی (کجا چه چیزی ذخیره می‌شود؟)

| نوع اطلاعات | محل امن ذخیره | وضعیت در گیت |
| --- | --- | --- |
| توکن ربات تلگرام | **فقط** فرم امن `dynamic_credentials` (`custom.telegram-bot`) | هرگز روی دیسک یا گیت نیست |
| `owner_id`، `bot_username`، `bot_id`، `timezone`، `state_dir` | فایل محلی `~/hooks/state/telegram/config.local.json` با مجوز `0600` | در `.gitignore` است و کامیت نمی‌شود |
| تاریخچه، صف، یادآورها، تنظیمات، بکاپ‌های وضعیت | پوشه‌ی `~/hooks/state/telegram/` با مجوز `0700` | خارج از ریپوزیتوری |

اگر از فایل تنظیمات محلی استفاده می‌کنی، قالب نمونه در `config.local.example.json` موجود است (هرگز توکن ربات را داخل این فایل نگذار!).

---

## ۵. اولین اجرا و تست سلامت

1. کارت‌های اجازه (شبکه به `api.telegram.org`، سرویس پس‌زمینه و هوک) را **داخل اپ Muse** تأیید کن.
2. رباتت (`@<YOUR_BOT>`) را در تلگرام باز کن و دکمه **Start** را بزن.
3. این دستورهای رایگان (صفر توکن) را امتحان کن:
   - `/status` — نمایش وضعیت سرویس شنونده، نسخه فعال، آخرین فعالیت Muse و صف پیام‌ها
   - `/menu` — منوی دکمه‌ای همه قابلیت‌ها
   - `/help` — فهرست کامل دستورها
   - `/doctor` — بررسی سلامت تنظیمات، ضربان سرویس، منطقه زمانی و دسترسی تلگرام
   - `/test` — تست رفت‌وبرگشت داخلی

---

## ۶. قابلیت‌های روزمره

- **زبان خودکار یا ثابت:** `/language` (یا `/language fa`، `/language en`، `/language auto`)
- **تنظیمات یکپارچه:** `/settings` (ساعات سکوت، نوع اعلان‌ها، نمایش وضعیت، زمان‌بندی بکاپ و به‌روزرسانی)
- **نمایش پیشرفت کار:** `/verbose quiet | normal | verbose | log`
- **یادآورهای زمان‌بندی‌شده:** `/later 2h بررسی ایمیل` یا `/remind` و `/reminders`
- **بکاپ حافظه:**
  - `/backup` (فوری و ضروری) یا `/backup full` (کامل)
  - `/backup status` (وضعیت زنده و آخرین بکاپ موفق)
  - `/backup schedule` (زمان‌بندی دوره‌ای، روزانه یا هفتگی)
  - `/backup list` (ارسال دوباره یا حذف بکاپ‌های قبلی)
- **موضوع‌ها (Topic) و جست‌وجو:** `/topic`، `/topics`، `/find`، `/history`، `/saved`، `/prompts`
- **توقف کار جاری:** `/cancel`

---

## ۷. ورودی صوتی (Voice Lock)

- به‌صورت پیش‌فرض **قفل است** (`voice_lock: true`) تا اتفاقی ویس پردازش نشود.
- برای بررسی وضعیت: `/voice status`
- برای باز کردن: `/voice on` (پل ابتدا آماده بودن مسیر دانلود و پوشه `state/voice/` را چک می‌کند؛ اگر آماده نباشد قفل را باز نمی‌کند)
- برای قفل کردن دوباره: `/voice off`
- **محدودیت حجم تلگرام:** دانلود فایل توسط ربات حداکثر **20 MB** و آپلود حداکثر **50 MB** است.

---

## ۸. نصب و به‌روزرسانی امن (GitHub Release + `/update`)

### روش اول: از داخل تلگرام با `/update`

1. دستور `/update` را بزن تا آخرین نسخه منتشرشده روی گیت‌هاب بررسی شود.
2. اگر نسخه جدید موجود باشد، خلاصه تغییرات و دکمه تأیید نمایش داده می‌شود. همچنین می‌توانی `/update apply` بزنی تا مستقیم وارد مرحله تأیید نهایی شوی.
3. پل فقط نسخه‌هایی را می‌پذیرد که:
   - فایل بررسی یکپارچگی **`SHA256SUMS.txt`** داشته باشند، و
   - از **کامیت ثابت ۴۰ کاراکتری** دانلود شوند، و
   - دارای امضای معتبر یا **GitHub Build Provenance Attestation** از workflow رسمی ریپوزیتوری باشند.
4. قبل از جایگزینی فایل‌ها، بکاپ گرفته می‌شود و بررسی ایستا در محیط محدود اجرا می‌شود.
5. **راه‌اندازی مجدد با محیط تازه (نکته مهم):** پس از جایگزینی فایل‌ها، به‌روزرسان مستقیم از داخل پردازش قدیمی شنونده ری‌استارت نمی‌کند. به جای آن یک نشانگر امن `restart-request.json` می‌نویسد و هوک `telegram-inbox` از طریق اسکریپت `bin/ensure-listener.sh` (در محیط تازه ایجنت) شنونده قدیمی را متوقف می‌کند، یک فرزند مستقل (`setsid nohup`) با ارث‌بری حافظه‌ای از محیط ایجنت بالا می‌آورد و `PID` جدید و ضربان تازه را تأیید می‌کند.
6. وقتی پیام «در انتظار راه‌اندازی مجدد» را دیدی، چند ثانیه صبر کن و با `/status` مطمئن شو شماره نسخه جدید فعال شده است.

### روش دوم: به‌روزرسانی دستی روی ماشین Muse

اگر به‌جای `/update` خواستی دستی به‌روزرسانی کنی (مثلاً هنگام پر بودن سقف درخواست گیت‌هاب):

```bash
cd ~/workspace/custom-connectors/custom.telegram-bot
git fetch origin --tags
git checkout vX.Y.Z
python3 tests/test_listener.py
bash bin/ensure-listener.sh --restart
```

اسکریپت `bash bin/ensure-listener.sh --restart` شنونده قبلی (و هر واحد قدیمی `systemd`) را متوقف و شنونده جدید را به‌عنوان فرزند مستقل محیط فعلی اجرا می‌کند و تنها زمانی خروجی `restart verified pid=<pid>` و کد `0` می‌دهد که `PID` جدید و زنده و ضربان تازه (< 45 ثانیه) را تأیید کرده باشد.

---

## ۹. عیب‌یابی خطاهای رایج

از این نسخه به بعد، خطاهای کاربرپسند همیشه سه بخش دارند: **(۱) علت به زبان ساده**، **(۲) وضعیت اطلاعات/نسخه فعلی**، و **(۳) قدم بعدی** (همراه با جزئیات فنی در انتها).

### خطای `409 Conflict`
- **معنی:** دو مصرف‌کننده هم‌زمان در حال خواندن `getUpdates` هستند یا وب‌هوک روی ربات فعال شده است.
- **راه‌حل:** هرگز `bin/tg.py get-updates` یا شنونده دوم را اجرا نکن. بررسی کن فقط یک `listener.py` فعال باشد و با `bash bin/ensure-listener.sh --restart` شنونده را تمیز ری‌استارت کن (اسکریپت به‌طور خودکار شنونده‌های سرگردان و هر واحد قدیمی `systemd` را متوقف می‌کند).

### خطای `407 Proxy Authentication Required`
- **معنی:** اعتبارنامه پروکسی خروجی Muse به درخت پردازشی ایجنت وابسته است (رمز قابل‌انتقال نیست). اگر شنونده زیر `systemd` اجرا شود، حتی با کپی تازه از متغیرهای محیطی، ظرف چند دقیقه خطای `407` یا قطعی تونل می‌گیرد.
- **راه‌حل:** هرگز شنونده را زیر `systemd` اجرا نکن. از داخل محیط ایجنت/هوک دستور `bash bin/ensure-listener.sh --restart` را اجرا کن تا شنونده به‌عنوان فرزند مستقل محیط ایجنت بالا بیاید (هیچ اعتبارنامه‌ای روی دیسک نوشته نمی‌شود).

### خطای GitHub `403` / سقف درخواست (`rate limit`)
- **معنی:** سقف درخواست گیت‌هاب برای آی‌پی خروجی مشترک پر شده است (بدون لاگین فقط **۶۰ درخواست در ساعت**). این خطا از ربات یا نسخه تو نیست.
- **راه‌حل:** پیام خطا ساعت تقریبی ریست شدن را نشان می‌دهد. تا آن ساعت پشت سر هم `/update` نزن؛ نسخه فعلی تو دست‌نخورده مانده است.

### خطای `Remote end closed connection without response`
- **معنی:** سرور یا پروکسی وسط راه اتصال را بدون جواب بست. معمولاً موقتی است.
- **راه‌حل:** چند دقیقه صبر کن و فقط یک بار دوباره امتحان کن.

### ربات جواب نمی‌دهد
1. در اپ Muse بررسی کن ماشین بیدار باشد.
2. دستور `/doctor` را بزن (اگر جواب داد، شنونده زنده است و مشکل از سمت کارگر یا صف است).
3. اگر `/doctor` هم جواب نداد، روی ماشین Muse وضعیت PID، لاگ و ناظر هوک را بررسی کن:
   ```bash
   cat ~/hooks/state/telegram/listener.pid
   tail -n 50 ~/hooks/state/telegram/listener-stdout.log
   bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh
   ```

---

## ۱۰. توقف، پاک‌سازی و حذف کامل

### توقف موقت ربات
ابتدا هوک `telegram-inbox` را در تنظیمات Muse خاموش کن (تا دوباره شنونده را بالا نیاورد)، سپس پردازش شنونده را متوقف کن:
```bash
[ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"
```

### پاک کردن داده‌های محلی پل
پس از خاموش کردن هوک `telegram-inbox`:
```bash
[ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"
rm -rf ~/hooks/state/telegram
```
*(این کار تنظیمات محلی `config.local.json` را هم پاک می‌کند؛ قبل از شروع دوباره باید آن را بسازی.)*

### باطل کردن یا حذف کامل ربات
1. در تلگرام به `@BotFather` برو.
2. برای تعویض توکن: `/revoke`
3. برای حذف همیشگی ربات: `/deletebot`
4. اعتبارنامه `custom.telegram-bot` را از بخش Credentials داخل اپ Muse حذف کن.

---

## ۱۱. نکات امنیتی ضروری

- **توکن فقط در Vault امن:** هرگز توکن ربات را در چت، فایل‌های گیت، یا اسکرین‌شات قرار نده.
- **حساب تلگرام خودت را قفل کن:** هر کسی به حساب تلگرام تو دسترسی داشته باشد، می‌تواند به عنوان مالک با Muse صحبت کند. حتماً **تأیید دو مرحله‌ای (2FA)** و **Passcode** تلگرام را فعال کن.
- **فایل‌های حساس و کلیدها:** سپر `SecretGuard` پیام‌های حاوی کلید یا رمز را مسدود می‌کند و یادآوری می‌کند فوراً پیام را حذف کنی؛ با این حال هیچ رمزی را عمداً در چت نفرست.
- **گروه‌ها:** اگر ربات در گروهی اضافه شود، فقط پیام‌های خود مالک که مستقیم `@<YOUR_BOT>` را منشن کنند یا روی پیام ربات ریپلای بزنند پذیرفته می‌شوند (مجوز گروه پس از ۳۰ دقیقه منقضی می‌شود). در گروه‌ها اطلاعات شخصی، حافظه یا فایل‌های خصوصی ارسال نکن.
- **مجوز نشست (Session Grants):** مجوزهای موقت داخل تلگرام حداکثر ۲ ساعت عمر دارند و از `/panel` یا `/new` قابل لغو هستند، و هرگز جایگزین کارت تأیید امن خود اپ Muse نمی‌شوند.
- **قبل از کامیت یا اشتراک‌گذاری:** اگر تغییراتی در کد می‌دهی، `python3 scripts/check_no_pii.py` را اجرا کن تا هیچ شناسه، ایمیل، شماره یا توکنی به مخزن وارد نشود.
