from __future__ import annotations

from typing import Any

SUPPORTED_LANGUAGES: tuple[str, ...] = ("ar", "dz", "fr")
DEFAULT_LANGUAGE = "ar"

LRI = "\u2066"
PDI = "\u2069"


def ltr(text: str) -> str:
    """Wrap text in Unicode LRI/PDI bidi isolates so numbers/symbols stay LTR in RTL lines."""
    return f"{LRI}{text}{PDI}"


def usd(amount: float) -> str:
    """Format a USD price with LRI/PDI bidi isolation (strictly USD only)."""
    if amount < 0:
        return f"{LRI}-${abs(amount):.2f}{PDI}"
    return f"{LRI}${amount:.2f}{PDI}"


def normalize_lang(lang: str | None, default: str = DEFAULT_LANGUAGE) -> str:
    if lang:
        cleaned = lang.strip().lower()
        if cleaned in SUPPORTED_LANGUAGES:
            return cleaned
    return default if default in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


MESSAGES: dict[str, dict[str, str]] = {
    "ar": {
        "welcome": (
            "👋 <b>أهلاً بك في بوت عروض AliExpress للجزائر 🇩🇿</b>\n\n"
            "أرسل لي أي رابط منتج من <b>AliExpress</b> (أو رقم المنتج مباشرة في الخاص)، "
            "وسأجهّز لك فوراً:\n"
            "• 💰 <b>الأسعار بالدولار (USD)</b>: السعر الأساسي، <b>سوبر ديلز</b>، <b>العملات</b>، و<b>عروض الباندل</b>\n"
            "• 🪙 رابط <b>تخفيض العملات (Coins)</b> و <b>صفحة العملات (Coins Hub)</b>\n"
            "• 📦 رابط <b>عروض الباندل (Bundle Deals +3)</b> و <b>SuperDeals</b>\n"
            "• 🇩🇿 تفاصيل <b>الشحن إلى الجزائر</b> وتنبيهات الجمارك والمنتجات المقيدة\n\n"
            "اختر لغتك المفضلة من الأزرار أدناه 👇"
        ),
        "help": (
            "📖 <b>دليل الاستخدام وأهم النصائح للمشترين من الجزائر 🇩🇿</b>\n\n"
            "<b>الأوامر المتاحة:</b>\n"
            "• /start — الترحيب واختيار اللغة\n"
            "• /lang — تغيير اللغة (العربية / الدارجة / الفرنسية)\n"
            "• /hot [كلمة بحث] — أشهر المنتجات الرائجة حالياً\n"
            "• /myid — عرض معرّف تيليغرام الخاص بك\n\n"
            "💡 <b>نصيحة صفحة العملات (Coins Hub):</b>\n"
            "للحصول على أعلى نسبة تخفيض بالعملات، اضغط على زر <b>🔥 صفحة العملات</b> "
            "ليُفتح المنتج داخل قسم العملات في تطبيق AliExpress، ثم اضغط <b>اشترِ الآن</b> "
            "مباشرة من هناك بدل إضافته إلى السلة العادية.\n\n"
            "📌 جميع الأسعار معروضة بالدولار الأمريكي (<b>USD</b>) فقط."
        ),
        "lang_choose": "🌐 اختر لغتك المفضلة:",
        "lang_saved": "✅ تم حفظ اللغة: <b>العربية</b>.",
        "lang_saved_toast": "✅ تم حفظ اللغة: العربية",
        "lang_btn_ar": "العربية",
        "lang_btn_dz": "🇩🇿 الدارجة",
        "lang_btn_fr": "🇫🇷 Français",
        "searching": "🔎 جاري استخراج الأسعار وتجهيز أفضل روابط التخفيض...",
        "product_not_found": (
            "❌ تعذّر العثور على تفاصيل هذا المنتج حالياً. "
            "تأكد من صحة رابط AliExpress أو أعد المحاولة بعد قليل."
        ),
        "cooldown_active": "⏳ يرجى الانتظار {seconds} ثانية قبل إرسال رابط جديد.",
        "generic_error": "⚠️ حدث خطأ مؤقت أثناء معالجة الطلب. يرجى المحاولة لاحقاً.",
        "myid_reply": (
            "🆔 <b>معلومات المعرّف الخاص بك:</b>\n"
            "• معرّف المستخدم: <code>{user_id}</code>\n"
            "• معرّف المحادثة: <code>{chat_id}</code>"
        ),
        "base_price_label": "💰 السعر",
        "welcome_deal_price_label": "🎁 سعر الترحيب (حساب جديد)",
        "super_deals_price_label": "⚡ سعر سوبر ديلز (SuperDeals)",
        "coins_price_label": "🪙 سعر العملات (Coins)",
        "coins_discount_only_label": "🪙 تخفيض العملات (Coins)",
        "bundle_price_label": "📦 سعر عروض الباندل (+3 قطع)",
        "coins_extra_in_app": "+ خصم العملات في التطبيق",
        "shipping_free_dz": "🇩🇿 شحن مجاني إلى الجزائر",
        "shipping_paid_dz": "🇩🇿 الشحن إلى الجزائر: {fee}",
        "shipping_trap_badge": "⚠️ شحن مرتفع!",
        "delivery_days": "⏱️ {days} يوم",
        "positive_rate_label": "⭐ تقييم المنتج الإيجابي",
        "reviews_count": "({count} مراجعة)",
        "sales_label": "📦 المبيعات",
        "store_label": "🏪 المتجر",
        "customs_warning": (
            "⚠️ <b>تنبيه الجمارك الجزائرية:</b> السعر الإجمالي يتجاوز \u2066$350+\u2069 "
            "— قد يخضع الطرد لإجراءات أو رسوم جمركية."
        ),
        "restricted_warning": (
            "🚨 <b>تحذير منتج مقيد ({keywords}):</b> هذا النوع من المنتجات قد يتعرض "
            "للتوقيف أو الحجز في الجمارك الجزائرية."
        ),
        "non_monetized_notice": (
            "ℹ️ هذا المنتج غير مشمول حالياً ببرنامج العمولة؛ تم تزويدك بالروابط المباشرة:"
        ),
        "similar_products_header": "✨ <b>بدائل مشابهة متاحة:</b>",
        "copyable_header": "✨ <b>عرض AliExpress — الأسعار وروابط التخفيض (USD)</b>",
        "copyable_coins_direct": "🪙 رابط تخفيض العملات (Coins):",
        "copyable_coins_hub": "🔥 رابط صفحة العملات (Coins Hub):",
        "copyable_bundle_deals": "📦 رابط عروض الباندل (Bundle Deals +3):",
        "copyable_super_deals": "⚡ رابط السوبر ديلز (SuperDeals):",
        "copyable_direct": "🛒 الرابط المباشر:",
        "copyable_footer": "💡 افتح رابط العملات في تطبيق AliExpress لأفضل تخفيض.",
        "btn_coins_direct": "🪙 تخفيض العملات",
        "btn_coins_hub": "🔥 صفحة العملات",
        "btn_bundle_verified": "📦 عروض الباندل ✨",
        "btn_bundle_unverified": "📦 عروض الباندل (+3)",
        "btn_super_deals": "⚡ سوبر ديلز",
        "btn_direct": "🛒 الرابط المباشر",
        "btn_copy": "📋 نص قابل للنسخ",
        "btn_lang": "🌐 AR/دارجة/FR",
        "hot_deals_header": "🔥 <b>أقوى العروض الرائجة على AliExpress (USD)</b>",
        "hot_deals_header_kw": "🔥 <b>أقوى العروض لـ «{keywords}» (USD)</b>",
        "no_hot_deals": "🔍 لم يتم العثور على عروض رائجة حالياً. جرّب كلمة بحث أخرى.",
        "hot_deal_open": "عرض المنتج",
        "admin_only": "⛔ هذا الأمر مخصص لمشرفي البوت فقط.",
        "admin_tracking_usage": "⚙️ الاستخدام: <code>/settracking &lt;tracking_id&gt;</code>",
        "admin_tracking_saved": "✅ تم تحديث معرّف التتبع إلى: <code>{tracking_id}</code>",
        "admin_enrichment_usage": "⚙️ الاستخدام: <code>/enrichment on</code> أو <code>/enrichment off</code>",
        "admin_enrichment_saved": "✅ تم ضبط حالة الإثراء الإضافي (Enrichment) إلى: <b>{state}</b>",
        "admin_stats_title": "📊 <b>إحصائيات البوت وحالة الإثراء</b>",
    },
    "dz": {
        "welcome": (
            "👋 <b>مرحبا بيك في بوت عروض AliExpress للجزائر 🇩🇿</b>\n\n"
            "ابعثلي أي رابط تاع منتج من <b>AliExpress</b> (ولا رقم المنتج مباشرة في البريفي)، "
            "ونجيبلك بالخف:\n"
            "• 💰 <b>السومات بالدولار (USD)</b>: السوم العادي، <b>السوبر ديلز</b>، <b>العملات</b>، و<b>الباندل</b>\n"
            "• 🪙 رابط <b>تخفيض العملات (Coins)</b> و <b>صفحة العملات (Coins Hub)</b>\n"
            "• 📦 رابط <b>الباندل (Bundle Deals +3)</b> و <b>SuperDeals</b>\n"
            "• 🇩🇿 سوم <b>التوصيل للجزائر</b> وتنبيهات الديوانة والسلعة الممنوعة\n\n"
            "خير اللغة لي تساعدك من تحت 👇"
        ),
        "help": (
            "📖 <b>كيفاش تستعمل البوت ونصائح للشراء من دزاير 🇩🇿</b>\n\n"
            "<b>الأوامر:</b>\n"
            "• /start — البداية وتخيير اللغة\n"
            "• /lang — تبديل اللغة (العربية / الدارجة / الفرنسية)\n"
            "• /hot [كلمة] — أقوى العروض لي راهم طالعين ضرك\n"
            "• /myid — تشوف الـ ID تاعك في تيليغرام\n\n"
            "💡 <b>حيلة صفحة العملات (Coins Hub):</b>\n"
            "باش تدي أكبر تخفيض بالعملات، كليكي على <b>🔥 Coins Hub</b> "
            "باش يتحل المنتج داخل صفحة العملات في التطبيق، وشري مباشرة بـ <b>Buy Now</b> "
            "بلا ما تحطو في السلة العادية.\n\n"
            "📌 كامل السومات راهم بالدولار (<b>USD</b>) برك."
        ),
        "lang_choose": "🌐 خير اللغة لي تساعدك:",
        "lang_saved": "✅ تم التبديل للـ <b>دارجة الجزائرية 🇩🇿</b>.",
        "lang_saved_toast": "✅ تم التبديل للدارجة الجزائرية 🇩🇿",
        "lang_btn_ar": "العربية",
        "lang_btn_dz": "🇩🇿 الدارجة",
        "lang_btn_fr": "🇫🇷 Français",
        "searching": "🔎 راني نخرج السومات ونجيبلك أحسن روابط التخفيض...",
        "product_not_found": (
            "❌ ما قدرتش نلقى هاد المنتج ضرك. "
            "فيريفي رابط AliExpress ولا عاود سيّي بعد شوية."
        ),
        "cooldown_active": "⏳ اصبر {seconds} ثانية قبل ما تبعث رابط واحد آخر.",
        "generic_error": "⚠️ صرا مشكل مؤقت، عاود سيّي من بعد شوية.",
        "myid_reply": (
            "🆔 <b>المعرّف تاعك:</b>\n"
            "• User ID: <code>{user_id}</code>\n"
            "• Chat ID: <code>{chat_id}</code>"
        ),
        "base_price_label": "💰 السوم",
        "welcome_deal_price_label": "🎁 سوم الترحيب (كونت جديد)",
        "super_deals_price_label": "⚡ سوم السوبر ديلز (SuperDeals)",
        "coins_price_label": "🪙 سوم العملات (Coins)",
        "coins_discount_only_label": "🪙 تخفيض العملات (Coins)",
        "bundle_price_label": "📦 سوم الباندل (+3 قطع)",
        "coins_extra_in_app": "+ تخفيض العملات في التطبيق",
        "shipping_free_dz": "🇩🇿 التوصيل باطل لدزاير",
        "shipping_paid_dz": "🇩🇿 التوصيل لدزاير: {fee}",
        "shipping_trap_badge": "⚠️ التوصيل غالي بزاف!",
        "delivery_days": "⏱️ {days} يوم",
        "positive_rate_label": "⭐ التقييم الإيجابي للمنتج",
        "reviews_count": "({count} تقييم)",
        "sales_label": "📦 المبيعات",
        "store_label": "🏪 الحانوت",
        "customs_warning": (
            "⚠️ <b>رد بالك من الديوانة:</b> السوم الكلي فايت \u2066$350+\u2069 "
            "— يقدر الكولي يخلص عليه رسوم في الجمارك الجزائرية."
        ),
        "restricted_warning": (
            "🚨 <b>تنبيه سلعة مقيدة ({keywords}):</b> هاد النوع تاع المنتجات "
            "يقدر يتبلوكا ولا يتحجز في الديوانة الجزائرية."
        ),
        "non_monetized_notice": (
            "ℹ️ هاد المنتج ما راهوش داخل في برنامج العمولة ضرك؛ هاك الروابط المباشرة:"
        ),
        "similar_products_header": "✨ <b>منتجات مشابهة مقترحة:</b>",
        "copyable_header": "✨ <b>عرض AliExpress — السومات وروابط التخفيض (USD)</b>",
        "copyable_coins_direct": "🪙 رابط تخفيض العملات (Coins):",
        "copyable_coins_hub": "🔥 رابط صفحة العملات (Coins Hub):",
        "copyable_bundle_deals": "📦 رابط الباندل (Bundle Deals +3):",
        "copyable_super_deals": "⚡ رابط السوبر ديلز (SuperDeals):",
        "copyable_direct": "🛒 الرابط المباشر:",
        "copyable_footer": "💡 حل رابط العملات في تطبيق AliExpress باش تدي أحسن تخفيض.",
        "btn_coins_direct": "🪙 رابط العملات",
        "btn_coins_hub": "🔥 Coins Hub",
        "btn_bundle_verified": "📦 باندل +3 ✨",
        "btn_bundle_unverified": "📦 باندل (+3 قطع)",
        "btn_super_deals": "⚡ SuperDeals",
        "btn_direct": "🛒 الرابط المباشر",
        "btn_copy": "📋 نسخ النص",
        "btn_lang": "🌐 AR/دارجة/FR",
        "hot_deals_header": "🔥 <b>أقوى العروض الطالعة في AliExpress (USD)</b>",
        "hot_deals_header_kw": "🔥 <b>أقوى العروض على «{keywords}» (USD)</b>",
        "no_hot_deals": "🔍 ما لقيناش عروض ضرك. جرب كلمة وحدة أخرى.",
        "hot_deal_open": "شوف المنتج",
        "admin_only": "⛔ هاد الأمر للأدمين تاع البوت برك.",
        "admin_tracking_usage": "⚙️ الاستعمال: <code>/settracking &lt;tracking_id&gt;</code>",
        "admin_tracking_saved": "✅ تبدّل الـ tracking ID إلى: <code>{tracking_id}</code>",
        "admin_enrichment_usage": "⚙️ الاستعمال: <code>/enrichment on</code> ولا <code>/enrichment off</code>",
        "admin_enrichment_saved": "✅ حالة الـ Enrichment ولات: <b>{state}</b>",
        "admin_stats_title": "📊 <b>إحصائيات البوت وحالة الـ Enrichment</b>",
    },
    "fr": {
        "welcome": (
            "👋 <b>Bienvenue sur le bot bons plans AliExpress Algérie 🇩🇿</b>\n\n"
            "Envoyez-moi n'importe quel lien <b>AliExpress</b> (ou l'ID produit en privé) "
            "pour recevoir instantanément :\n"
            "• 💰 <b>Prix en USD</b> : prix de base, <b>SuperDeals</b>, <b>Pièces (Coins)</b> et <b>Bundle Deals</b>\n"
            "• 🪙 Liens <b>Pièces (Coins Direct)</b> et <b>Coins Hub</b>\n"
            "• 📦 Liens <b>Bundle Deals (3+)</b> et <b>SuperDeals</b>\n"
            "• 🇩🇿 Frais de <b>livraison vers l'Algérie</b>, alertes douane et articles restreints\n\n"
            "Choisissez votre langue ci-dessous 👇"
        ),
        "help": (
            "📖 <b>Guide d'utilisation &amp; astuces AliExpress Algérie 🇩🇿</b>\n\n"
            "<b>Commandes disponibles :</b>\n"
            "• /start — Accueil et choix de langue\n"
            "• /lang — Changer de langue (Arabe / Darija / Français)\n"
            "• /hot [mots-clés] — Meilleures offres tendances du moment\n"
            "• /myid — Afficher votre identifiant Telegram\n\n"
            "💡 <b>Astuce Coins Hub :</b>\n"
            "Pour maximiser la réduction en Pièces, appuyez sur <b>🔥 Coins Hub</b> "
            "pour ouvrir le produit dans l'espace Pièces de l'application AliExpress, "
            "puis utilisez <b>Acheter maintenant</b> directement au lieu du panier classique.\n\n"
            "📌 Tous les montants sont affichés en dollars américains (<b>USD</b>) uniquement."
        ),
        "lang_choose": "🌐 Choisissez votre langue :",
        "lang_saved": "✅ Langue enregistrée : <b>Français 🇫🇷</b>.",
        "lang_saved_toast": "✅ Langue enregistrée : Français 🇫🇷",
        "lang_btn_ar": "العربية",
        "lang_btn_dz": "🇩🇿 الدارجة",
        "lang_btn_fr": "🇫🇷 Français",
        "searching": "🔎 Extraction des prix et génération des meilleurs liens...",
        "product_not_found": (
            "❌ Impossible de récupérer ce produit pour le moment. "
            "Vérifiez le lien AliExpress ou réessayez dans un instant."
        ),
        "cooldown_active": "⏳ Veuillez patienter {seconds}s avant d'envoyer un autre lien.",
        "generic_error": "⚠️ Erreur temporaire lors du traitement. Veuillez réessayer.",
        "myid_reply": (
            "🆔 <b>Vos identifiants :</b>\n"
            "• ID Utilisateur : <code>{user_id}</code>\n"
            "• ID Chat : <code>{chat_id}</code>"
        ),
        "base_price_label": "💰 Prix",
        "welcome_deal_price_label": "🎁 Offre de bienvenue",
        "super_deals_price_label": "⚡ Prix SuperDeals",
        "coins_price_label": "🪙 Prix Pièces (Coins)",
        "coins_discount_only_label": "🪙 Réduction Pièces (Coins)",
        "bundle_price_label": "📦 Prix Bundle Deals (3+)",
        "coins_extra_in_app": "+ remise Pièces dans l'app",
        "shipping_free_dz": "🇩🇿 Livraison gratuite vers l'Algérie",
        "shipping_paid_dz": "🇩🇿 Livraison Algérie : {fee}",
        "shipping_trap_badge": "⚠️ Frais élevés !",
        "delivery_days": "⏱️ {days} j",
        "positive_rate_label": "⭐ Avis positifs produit",
        "reviews_count": "({count} avis)",
        "sales_label": "📦 Ventes",
        "store_label": "🏪 Boutique",
        "customs_warning": (
            "⚠️ <b>Alerte Douane Algérie :</b> le total dépasse \u2066$350+\u2069 "
            "— le colis peut être soumis à des droits de douane."
        ),
        "restricted_warning": (
            "🚨 <b>Article potentiellement restreint ({keywords}) :</b> risque de blocage "
            "ou de saisie à la douane algérienne."
        ),
        "non_monetized_notice": (
            "ℹ️ Ce produit n'est pas éligible à l'affiliation actuellement ; voici les liens directs :"
        ),
        "similar_products_header": "✨ <b>Alternatives similaires :</b>",
        "copyable_header": "✨ <b>Bon plan AliExpress — Prix &amp; liens promo (USD)</b>",
        "copyable_coins_direct": "🪙 Lien Pièces Direct (Coins) :",
        "copyable_coins_hub": "🔥 Lien Coins Hub :",
        "copyable_bundle_deals": "📦 Lien Bundle Deals (3+) :",
        "copyable_super_deals": "⚡ Lien SuperDeals :",
        "copyable_direct": "🛒 Lien Direct :",
        "copyable_footer": "💡 Ouvrez le lien Pièces dans l'app AliExpress pour la meilleure remise.",
        "btn_coins_direct": "🪙 Pièces Direct",
        "btn_coins_hub": "🔥 Coins Hub",
        "btn_bundle_verified": "📦 Bundle Deals ✨",
        "btn_bundle_unverified": "📦 Bundle Deals (3+)",
        "btn_super_deals": "⚡ SuperDeals",
        "btn_direct": "🛒 Lien Direct",
        "btn_copy": "📋 Texte à copier",
        "btn_lang": "🌐 AR/دارجة/FR",
        "hot_deals_header": "🔥 <b>Meilleures offres tendances AliExpress (USD)</b>",
        "hot_deals_header_kw": "🔥 <b>Top offres pour « {keywords} » (USD)</b>",
        "no_hot_deals": "🔍 Aucune offre tendance trouvée. Essayez un autre mot-clé.",
        "hot_deal_open": "Voir le produit",
        "admin_only": "⛔ Cette commande est réservée aux administrateurs.",
        "admin_tracking_usage": "⚙️ Utilisation : <code>/settracking &lt;tracking_id&gt;</code>",
        "admin_tracking_saved": "✅ Tracking ID mis à jour : <code>{tracking_id}</code>",
        "admin_enrichment_usage": "⚙️ Utilisation : <code>/enrichment on</code> ou <code>/enrichment off</code>",
        "admin_enrichment_saved": "✅ Statut d'enrichissement défini sur : <b>{state}</b>",
        "admin_stats_title": "📊 <b>Statistiques du bot &amp; Enrichissement</b>",
    },
}


def t(lang: str, key: str, **kwargs: Any) -> str:
    """Return a localized string with fallback to Arabic ('ar')."""
    locale = normalize_lang(lang)
    template = MESSAGES.get(locale, MESSAGES[DEFAULT_LANGUAGE]).get(key)
    if template is None:
        template = MESSAGES[DEFAULT_LANGUAGE].get(key, key)
    if kwargs:
        return template.format(**kwargs)
    return template
