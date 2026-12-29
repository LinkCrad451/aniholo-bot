# AniHolo Dual Bot — সেটআপ

## ১. আগে টোকেন বদলান
@BotFather → /mybots → বট → API Token → Revoke। নতুন টোকেন কোনো ফাইলে বা GitHub-এ লিখবেন না।

## ২. ব্যাকআপ চ্যানেল
1. একটা **Private** চ্যানেল খুলুন এবং বটকে অ্যাডমিন করুন (Post Messages)।
2. চ্যানেলের ID (`-100...`) বের করুন: চ্যানেলের একটা মেসেজ @userinfobot-এ ফরওয়ার্ড করুন।
3. সেটা `BACKUP_CHANNEL`-এ বসান।

ডাটাবেস ব্যাকআপ যাবে নতুন এপিসোড যোগ করলে, প্রতি ২৪ ঘণ্টায়, আর /backup দিলে।
এরপর আপলোড করা ফাইলের কপিও এই চ্যানেলে জমা হবে (আগের ফাইলগুলো নয়)।

## ৩. GitHub
github.com → New repository → **Private** → "uploading an existing file" → এই ফোল্ডারের সব ফাইল দিন।
`.env`, `env.txt`, `dual.db` কখনো আপলোড করবেন না।

## ৪. Railway (হোস্টিং)
1. railway.com → GitHub দিয়ে লগইন → New Project → Deploy from GitHub repo।
2. সার্ভিসে Volume যোগ করুন, mount path: `/data` (না দিলে প্রতি ডিপ্লয়ে ডাটা মুছে যাবে)।
3. Variables-এ `.env.example`-এর সব লাইন বসান, `BOT_TOKEN` আর `ADMIN_IDS` পূরণ করুন।
4. Deploy। পিসিতে বট চলতে থাকলে বন্ধ করুন, একসাথে দুই জায়গায় চলবে না।

## ৫. পুরনো ডাটা ফেরানো
বটকে `dual.db` ফাইলটা পাঠান, ক্যাপশনে `/restore` লিখে।
