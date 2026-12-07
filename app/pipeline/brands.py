"""Словарь автобрендов/моделей и чистка image_prompt: FLUX путает марки и эмблемы.

Если в промпте картинки встретилась марка или модель, она вырезается, а кадр
становится обобщённым («a modern car …, side profile view, no badges, no logos»).
"""

import re

BRANDS = [
    "Toyota", "Lexus", "Honda", "Acura", "Nissan", "Infiniti", "Mazda", "Subaru", "Suzuki",
    "Mitsubishi", "Daihatsu", "Isuzu", "BMW", "Mercedes-Benz", "Mercedes", "Maybach", "AMG",
    "Audi", "Volkswagen", "VW", "Porsche", "Opel", "Skoda", "Škoda", "Seat", "Cupra", "Ford",
    "Chevrolet", "Cadillac", "Buick", "GMC", "Dodge", "Chrysler", "Jeep", "Ram", "Lincoln",
    "Tesla", "Rivian", "Lucid", "Hyundai", "Kia", "Genesis", "SsangYong", "Volvo", "Polestar",
    "Saab", "Renault", "Peugeot", "Citroen", "Citroën", "DS", "Fiat", "Alfa Romeo", "Lancia",
    "Maserati", "Ferrari", "Lamborghini", "Pagani", "Bugatti", "Bentley", "Rolls-Royce",
    "Aston Martin", "McLaren", "Lotus", "Jaguar", "Land Rover", "Range Rover", "Mini", "Smart",
    "Dacia", "Lada", "ВАЗ", "UAZ", "УАЗ", "GAZ", "ГАЗ", "Moskvich", "Москвич", "Aurus", "Haval",
    "Geely", "Chery", "Exeed", "Omoda", "Jaecoo", "Tenet", "Changan", "Great Wall", "GWM", "Tank",
    "BYD", "Zeekr", "Lynk & Co", "Lynk", "NIO", "Xpeng", "Li Auto", "Lixiang", "Avatr", "Voyah",
    "Dongfeng", "FAW", "Hongqi", "JAC", "Jetour", "Jetta", "Kaiyi", "Belgee", "Solaris", "Evolute",
    "Ora", "Wey", "MG", "SAIC", "Baic", "Foton", "Livan", "Bestune", "Soueast", "Lifan",
    "Тойота", "Лексус", "Хонда", "Ниссан", "Мазда", "Субару", "Сузуки", "Митсубиси", "БМВ",
    "Мерседес", "Ауди", "Фольксваген", "Порше", "Шкода", "Форд", "Шевроле", "Тесла", "Хендай",
    "Хёндэ", "Киа", "Вольво", "Рено", "Пежо", "Ситроен", "Фиат", "Феррари", "Ламборгини",
    "Бентли", "Ягуар", "Лада", "Хавейл", "Хавал", "Джили", "Чери", "Чанган", "Бид", "Ленд Ровер",
]
MODELS = [
    "Camry", "Corolla", "RAV4", "Land Cruiser", "Prius", "Highlander", "Hilux", "Yaris", "Civic",
    "Accord", "CR-V", "Mustang", "F-150", "Bronco", "Explorer", "Cybertruck", "Model 3", "Model S",
    "Model X", "Model Y", "Golf", "Passat", "Tiguan", "Polo", "Touareg", "Octavia", "Rapid",
    "Kodiaq", "Karoq", "Granta", "Vesta", "Niva", "Largus", "Priora", "Xray", "Patriot", "Hunter",
    "Senat", "Jolion", "Dargo", "Tiggo", "Arrizo", "Monjaro", "Coolray", "Atlas", "Tugella",
    "Sportage", "Sorento", "Rio", "Creta", "Solaris", "Tucson", "Santa Fe", "Corvette", "Camaro",
    "Wrangler", "Defender", "Discovery", "Cayenne", "Macan", "Taycan", "Panamera", "Huracan",
    "Urus", "Aventador", "Veyron", "Q7", "Q5", "X5", "X6", "X7", "GLE", "GLS", "Sprinter",
    "Камри", "Королла", "Гранта", "Веста", "Нива", "Ларгус", "Солярис",
]
# слова, совпадающие с обычными английскими: ловим только в написании с заглавной буквы
_AMBIGUOUS = {"Mini", "Smart", "Ram", "Rapid", "Rio", "Polo", "Golf", "Tank", "Wey", "Ora",
              "Atlas", "Hunter", "Patriot", "Lynk", "Genesis", "Discovery", "Defender", "Lotus",
              "Seat", "Jetta", "Tenet", "Largus", "DS", "MG", "Lucid", "Bid"}
_VEHICLE_NOUN = re.compile(r"\b(car|cars|suv|sedan|crossover|hatchback|truck|pickup|van|coupe|"
                           r"wagon|minivan|vehicle|automobile)\b", re.IGNORECASE)
_MODEL_TAIL = r"(?:[\s-]+[A-Za-z]{0,3}\d[\w-]*)*"
ABSTRACT_DEFAULT = ("empty highway at sunset with golden sky, wide landscape, no cars, no vehicles, "
                    "no people, no text, no logos")
SAFE_SUFFIX = "side profile view, no badges, no logos, no text"


def _pattern(words: list[str]) -> re.Pattern[str]:
    alt = "|".join(sorted((re.escape(w) for w in words), key=len, reverse=True))
    return re.compile(rf"(?<![\w-])(?:{alt})(?![\w])", re.IGNORECASE)


_ALL = [w for w in dict.fromkeys(BRANDS + MODELS) if w not in _AMBIGUOUS]
_RE_FREE = _pattern(_ALL)
_RE_AMBIG = re.compile(r"(?<![\w-])(?:" + "|".join(sorted(map(re.escape, _AMBIGUOUS), key=len,
                                                          reverse=True)) + r")(?![\w])")


def find_brands(text: str) -> list[str]:
    """Марки и модели, упомянутые в тексте (в порядке появления, без повторов)."""
    found = [m.group(0) for m in _RE_FREE.finditer(text)] + \
            [m.group(0) for m in _RE_AMBIG.finditer(text)]
    seen: dict[str, None] = {}
    for f in found:
        seen.setdefault(f.lower(), None)
    return list(seen)


def mentions_brand(text: str) -> bool:
    return bool(find_brands(text))


_NOUNS = r"(?:suv|sedan|crossover|hatchback|truck|pickup|van|coupe|wagon|minivan|vehicle|automobile)"


def _tidy(text: str) -> str:
    text = re.sub(r"\bcar(\s+car)+\b", "car", text, flags=re.IGNORECASE)
    text = re.sub(rf"\bcar\s+({_NOUNS})\b", r"\1", text, flags=re.IGNORECASE)
    text = re.sub(rf"\b({_NOUNS})\s+car\b", r"\1", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+([,.])", r"\1", text)
    text = re.sub(r"(,\s*){2,}", ", ", text)
    return re.sub(r"\s{2,}", " ", text).strip(" ,")


def sanitize_prompt(prompt: str, force_generic: bool = False) -> tuple[str, list[str]]:
    """Заменить марки/модели в промпте картинки на «car». Возвращает (чистый промпт, найденные марки).

    Если марки были (или force_generic) — добавляет обобщающий хвост без эмблем."""
    removed = find_brands(prompt)
    clean = prompt
    if removed:
        for rx in (_RE_FREE, _RE_AMBIG):
            clean = re.sub(rf"{rx.pattern}{_MODEL_TAIL}", "car", clean, flags=rx.flags)
        clean = _tidy(clean)
        if not _VEHICLE_NOUN.search(clean):
            clean = f"a modern car, {clean}" if clean else "a modern car"
    if removed or force_generic:
        # свои «no logos/badges/text» модели уже могли написать — не дублируем
        clean = re.sub(r",?\s*no (?:badges|logos|text)\b[^,.]*", "", clean, flags=re.IGNORECASE).rstrip(". ,")
        clean = f"{clean}, {SAFE_SUFFIX}"
    return clean, removed


def has_vehicle(text: str) -> bool:
    return bool(_VEHICLE_NOUN.search(text))


def abstract_scene(prompt: str) -> tuple[str, bool]:
    """Кадр без автомобилей: если в промпте есть марка или транспорт — заменяется на безопасный
    (дорога на закате). Возвращает (промпт, был_заменён)."""
    if mentions_brand(prompt) or has_vehicle(prompt):
        return ABSTRACT_DEFAULT, True
    return f"{prompt.rstrip('. ,')}, no cars, no vehicles, no text, no logos", False
