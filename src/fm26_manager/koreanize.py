"""Deterministic, offline Korean transliteration for generated-player names.

This module intentionally separates *name selection* from save-file mutation.  It
uses small, high-value exception dictionaries first and an extensible set of
language-aware spelling rules as a fallback.  It does not call an external API.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


@dataclass(frozen=True)
class KoreanizationResult:
    """One deterministic Korean-name suggestion and its provenance."""

    original_name: str
    korean_name: str
    confidence: float
    source: str
    language: str
    untranslated_tokens: Tuple[str, ...] = ()


_LANGUAGE_BY_NATIONALITY: Dict[str, str] = {}


def _register_nationalities(language: str, values: Iterable[str]) -> None:
    for value in values:
        _LANGUAGE_BY_NATIONALITY[value] = language


_register_nationalities(
    "english",
    (
        "england", "english", "잉글랜드", "scotland", "scottish", "스코틀랜드",
        "wales", "welsh", "웨일스", "northern ireland", "북아일랜드", "ireland",
        "irish", "아일랜드", "united states", "usa", "american", "미국", "canada",
        "canadian", "캐나다", "australia", "australian", "호주", "new zealand",
        "뉴질랜드", "jamaica", "자메이카", "ghana", "가나", "nigeria", "나이지리아",
        "south africa", "남아프리카 공화국", "zimbabwe", "짐바브웨", "kenya", "케냐",
    ),
)
_register_nationalities(
    "spanish",
    (
        "spain", "spanish", "스페인", "argentina", "아르헨티나", "uruguay", "우루과이",
        "chile", "칠레", "colombia", "콜롬비아", "peru", "페루", "ecuador", "에콰도르",
        "venezuela", "베네수엘라", "paraguay", "파라과이", "bolivia", "볼리비아",
        "mexico", "멕시코", "costa rica", "코스타리카", "panama", "파나마",
        "honduras", "온두라스", "guatemala", "과테말라", "el salvador", "엘살바도르",
        "dominican republic", "도미니카 공화국", "cuba", "쿠바", "puerto rico",
        "푸에르토리코", "equatorial guinea", "적도 기니",
    ),
)
_register_nationalities(
    "portuguese",
    (
        "portugal", "portuguese", "포르투갈", "brazil", "brazilian", "브라질",
        "angola", "앙골라", "mozambique", "모잠비크", "cape verde", "cabo verde",
        "카보베르데", "guinea-bissau", "기니비사우", "sao tome and principe",
        "상투메 프린시페",
    ),
)
_register_nationalities(
    "french",
    (
        "france", "french", "프랑스", "senegal", "세네갈", "ivory coast",
        "cote d'ivoire", "côte d’ivoire", "코트디부아르", "mali", "말리", "guinea",
        "기니", "burkina faso", "부르키나파소", "cameroon", "카메룬", "dr congo",
        "democratic republic of congo", "콩고 민주 공화국", "gabon", "가봉", "algeria",
        "알제리", "morocco", "모로코", "tunisia", "튀니지", "haiti", "아이티",
    ),
)
_register_nationalities(
    "german",
    ("germany", "german", "독일", "austria", "오스트리아", "switzerland", "스위스"),
)
_register_nationalities(
    "italian", ("italy", "italian", "이탈리아", "san marino", "산마리노")
)
_register_nationalities(
    "dutch", ("netherlands", "dutch", "네덜란드", "suriname", "수리남")
)
_register_nationalities(
    "slavic",
    (
        "poland", "폴란드", "czech republic", "czechia", "체코", "slovakia", "슬로바키아",
        "croatia", "크로아티아", "serbia", "세르비아", "bosnia and herzegovina",
        "보스니아 헤르체고비나", "montenegro", "몬테네그로", "slovenia", "슬로베니아",
        "north macedonia", "북마케도니아", "russia", "러시아", "ukraine", "우크라이나",
        "belarus", "벨라루스", "bulgaria", "불가리아",
    ),
)
_register_nationalities(
    "nordic",
    (
        "sweden", "스웨덴", "norway", "노르웨이", "denmark", "덴마크", "iceland",
        "아이슬란드", "finland", "핀란드", "faroe islands", "페로 제도",
    ),
)
_register_nationalities(
    "turkish",
    (
        "turkey", "turkiye", "türkiye", "튀르키예", "터키", "azerbaijan",
        "azerbaijani", "아제르바이잔",
    ),
)
_register_nationalities(
    "korean", ("south korea", "korea republic", "republic of korea", "대한민국", "한국")
)
_register_nationalities("japanese", ("japan", "japanese", "일본"))
_register_nationalities("chinese", ("china", "chinese", "중국", "chinese taipei", "대만"))
_register_nationalities(
    "arabic",
    (
        "saudi arabia", "사우디아라비아", "egypt", "이집트", "iraq", "이라크", "jordan",
        "요르단", "syria", "시리아", "lebanon", "레바논", "qatar", "카타르", "kuwait",
        "쿠웨이트", "united arab emirates", "아랍에미리트", "oman", "오만", "bahrain",
        "바레인", "sudan", "수단", "libya", "리비아",
    ),
)


# Whole-name exceptions are deliberately few.  The token dictionaries below
# provide much better reuse for FM's generated combinations.
_FULL_NAME_EXCEPTIONS: Dict[Tuple[str, str], str] = {
    ("cristiano ronaldo", "portuguese"): "크리스티아누 호날두",
    ("joao felix", "portuguese"): "주앙 펠릭스",
    ("jose mourinho", "portuguese"): "조제 모리뉴",
    ("frenkie de jong", "dutch"): "프렝키 더 용",
}


_GLOBAL_TOKENS: Dict[str, str] = {
    "alex": "알렉스", "alexander": "알렉산더", "ben": "벤", "benjamin": "벤저민",
    "daniel": "다니엘", "david": "다비드", "gabriel": "가브리엘", "leo": "레오",
    "leon": "레온", "luca": "루카", "marco": "마르코", "mario": "마리오",
    "nicolas": "니콜라", "samuel": "사무엘", "victor": "빅토르",
    "silva": "실바", "santos": "산투스", "costa": "코스타", "martinez": "마르티네스",
    "garcia": "가르시아", "rodriguez": "로드리게스", "gonzalez": "곤살레스",
    "fernandez": "페르난데스", "lopez": "로페스", "sanchez": "산체스",
    "perez": "페레스", "kim": "김", "lee": "이", "park": "박", "choi": "최",
    "jung": "정", "jeong": "정", "kang": "강", "cho": "조", "jo": "조",
    "yoon": "윤", "lim": "임", "im": "임", "han": "한", "shin": "신",
    "ali": "알리", "omar": "오마르", "hassan": "하산", "hussein": "후세인",
    "ahmed": "아흐메드", "mohamed": "모하메드", "muhammad": "무함마드",
    "abdullah": "압둘라", "ibrahim": "이브라힘", "neill": "닐", "connor": "코너",
}


_LANGUAGE_TOKENS: Dict[str, Dict[str, str]] = {
    "english": {
        "charles": "찰스", "edward": "에드워드", "george": "조지", "henry": "헨리",
        "cameron": "캐머런",
        "jack": "잭", "james": "제임스", "john": "존", "joseph": "조지프",
        "mark": "마크", "martin": "마틴", "michael": "마이클", "paul": "폴",
        "peter": "피터", "richard": "리처드", "robert": "로버트", "simon": "사이먼",
        "thomas": "토머스", "william": "윌리엄", "smith": "스미스", "jones": "존스",
        "brown": "브라운", "williams": "윌리엄스", "taylor": "테일러",
        "davies": "데이비스", "wilson": "윌슨", "anderson": "앤더슨",
        "thompson": "톰프슨", "walker": "워커", "white": "화이트", "harris": "해리스",
        "oneill": "오닐", "o'neill": "오닐", "mcdonald": "맥도널드",
    },
    "spanish": {
        "jose": "호세", "juan": "후안", "javier": "하비에르", "jorge": "호르헤",
        "jesus": "헤수스", "miguel": "미겔", "manuel": "마누엘", "carlos": "카를로스",
        "sergio": "세르히오", "alejandro": "알레한드로", "diego": "디에고",
        "pablo": "파블로", "raul": "라울", "enrique": "엔리케", "angel": "앙헬",
        "alvarez": "알바레스", "gomez": "고메스", "jimenez": "히메네스",
        "hernandez": "에르난데스", "munoz": "무뇨스", "ramirez": "라미레스",
        "ruiz": "루이스", "diaz": "디아스", "torres": "토레스", "navarro": "나바로",
        "marcelo": "마르셀로",
    },
    "portuguese": {
        "joao": "주앙", "jose": "조제", "jorge": "조르즈", "jesus": "제수스",
        "miguel": "미겔", "manuel": "마누엘", "paulo": "파울루", "pedro": "페드루",
        "tiago": "티아구", "diogo": "디오구", "andre": "안드레", "bruno": "브루누",
        "ricardo": "히카르두", "ronaldo": "호날두", "cristiano": "크리스티아누",
        "felix": "펠릭스", "moutinho": "모티뉴", "mourinho": "모리뉴",
        "oliveira": "올리베이라", "souza": "소자", "sousa": "소자",
        "pereira": "페레이라", "carvalho": "카르발류", "ferreira": "페레이라",
        "almeida": "알메이다", "nascimento": "나시멘투", "conceicao": "콘세이상",
        "carlos": "카를루스", "marcelo": "마르셀루",
    },
    "french": {
        "jean": "장", "pierre": "피에르", "luc": "뤼크", "louis": "루이",
        "antoine": "앙투안", "francois": "프랑수아", "franck": "프랑크",
        "thierry": "티에리", "olivier": "올리비에", "laurent": "로랑",
        "michel": "미셸", "christophe": "크리스토프", "nicolas": "니콜라",
        "dubois": "뒤부아", "bernard": "베르나르", "robert": "로베르",
        "richard": "리샤르", "petit": "프티", "durand": "뒤랑", "leroy": "르루아",
        "moreau": "모로", "simon": "시몽",
        "frederic": "프레데리크",
    },
    "german": {
        "johannes": "요하네스", "johann": "요한", "hans": "한스", "karl": "카를",
        "klaus": "클라우스", "jurgen": "위르겐", "joachim": "요아힘",
        "friedrich": "프리드리히", "muller": "뮐러", "schmidt": "슈미트",
        "schneider": "슈나이더", "fischer": "피셔", "weber": "베버", "meyer": "마이어",
        "wagner": "바그너", "becker": "베커", "hoffmann": "호프만", "schafer": "셰퍼",
    },
    "italian": {
        "giovanni": "조반니", "giuseppe": "주세페", "francesco": "프란체스코",
        "alessandro": "알레산드로", "andrea": "안드레아", "lorenzo": "로렌초",
        "matteo": "마테오", "marco": "마르코", "paolo": "파올로", "luigi": "루이지",
        "rossi": "로시", "russo": "루소", "ferrari": "페라리", "esposito": "에스포시토",
        "bianchi": "비안키", "romano": "로마노", "ricci": "리치", "marino": "마리노",
    },
    "dutch": {
        "frenkie": "프렝키", "johan": "요한", "jan": "얀", "pieter": "피터",
        "willem": "빌럼", "dirk": "디르크", "koen": "쿤", "dejong": "더용",
        "jong": "용", "dijk": "데이크", "berg": "베르흐", "vries": "프리스",
        "smit": "스밋", "bakker": "바커", "visser": "피서", "meijer": "메이어",
    },
    "slavic": {
        "ivan": "이반", "nikola": "니콜라", "aleksandar": "알렉산다르",
        "aleksandr": "알렉산드르", "vladimir": "블라디미르", "dmitri": "드미트리",
        "dmitry": "드미트리", "sergei": "세르게이", "sergey": "세르게이",
        "mikhail": "미하일", "andrei": "안드레이", "andriy": "안드리",
        "kovacic": "코바치치", "jovanovic": "요바노비치", "petrovic": "페트로비치",
        "novak": "노바크", "kowalski": "코발스키", "nowak": "노바크",
        "dorde": "조르제", "pawel": "파베우",
    },
    "nordic": {
        "erik": "에리크", "anders": "안데르스", "lars": "라르스", "sven": "스벤",
        "hans": "한스", "bjorn": "비에른", "nils": "닐스", "johan": "요한",
        "hansen": "한센", "johansen": "요한센", "olsen": "올센", "larsen": "라르센",
        "nielsen": "닐센", "eriksen": "에릭센", "andersson": "안데르손",
    },
    "turkish": {
        "mehmet": "메흐메트", "mustafa": "무스타파", "emre": "엠레", "hakan": "하칸",
        "burak": "부라크", "arda": "아르다", "yilmaz": "이을마즈", "kaya": "카야",
        "demir": "데미르", "sahin": "샤힌", "celik": "첼리크", "yildiz": "이을드즈",
        "serxan": "세르한",
    },
    "korean": {
        "min": "민", "jun": "준", "jin": "진", "hyun": "현", "sung": "성",
        "seong": "성", "young": "영", "yeong": "영", "woo": "우", "wook": "욱",
        "ho": "호", "su": "수", "soo": "수", "jae": "재", "tae": "태",
        "dong": "동", "hwan": "환", "hee": "희", "hui": "희", "bin": "빈",
    },
    "japanese": {
        "hiroshi": "히로시", "takashi": "다카시", "kenji": "겐지", "shinji": "신지",
        "daichi": "다이치", "kenta": "겐타", "yuki": "유키", "haruto": "하루토",
        "sato": "사토", "suzuki": "스즈키", "takahashi": "다카하시", "tanaka": "다나카",
        "watanabe": "와타나베", "ito": "이토", "yamamoto": "야마모토",
        "nakamura": "나카무라", "kobayashi": "고바야시", "kato": "가토",
    },
    "chinese": {
        "wang": "왕", "li": "리", "zhang": "장", "liu": "류", "chen": "천",
        "yang": "양", "huang": "황", "zhao": "자오", "wu": "우", "zhou": "저우",
        "xu": "쉬", "sun": "쑨", "ma": "마", "zhu": "주", "hu": "후",
        "lin": "린", "guo": "궈", "he": "허", "gao": "가오", "luo": "뤄",
    },
    "arabic": {
        "abdul": "압둘", "abdel": "압델", "rahman": "라흐만", "khalid": "칼리드",
        "khaled": "칼레드", "youssef": "유세프", "yusuf": "유수프", "mahmoud": "마흐무드",
        "hamza": "함자", "karim": "카림", "tariq": "타리크", "saeed": "사이드",
    },
}


_PREFIXES: Dict[str, Dict[str, str]] = {
    "generic": {
        "al": "알", "el": "엘", "bin": "빈", "ibn": "이븐", "abu": "아부",
        "mac": "맥", "mc": "맥", "st": "세인트", "saint": "세인트",
    },
    "spanish": {"de": "데", "del": "델", "la": "라", "las": "라스", "los": "로스"},
    "portuguese": {"de": "드", "da": "다", "do": "두", "das": "다스", "dos": "두스"},
    "french": {
        "d": "드",
        "de": "드",
        "du": "뒤",
        "des": "데",
        "le": "르",
        "la": "라",
    },
    "italian": {"di": "디", "de": "데", "del": "델", "della": "델라"},
    "dutch": {"de": "더", "den": "던", "van": "판", "ter": "테르", "ten": "텐"},
    "german": {"von": "폰", "zu": "추", "zur": "추어"},
    "arabic": {"al": "알", "el": "엘", "bin": "빈", "ibn": "이븐", "abu": "아부"},
}


_CYRILLIC_TO_LATIN = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
        "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
)


# NFKD intentionally does not decompose several Latin letters used heavily in
# European, Turkic and African names.  Display transliteration and dictionary
# lookup have different needs: pronunciation keeps distinctions such as
# ``č -> ch`` and Polish ``ł -> w``, while lookup remains accent-insensitive.
_KEY_COMPATIBILITY_TRANSLATION = str.maketrans(
    {
        "đ": "d", "ð": "d", "ł": "l", "ə": "e", "ı": "i", "ø": "o",
        "þ": "th", "æ": "ae", "œ": "oe", "ŋ": "ng",
    }
)
_ROMAN_COMPATIBILITY_TRANSLATION = str.maketrans(
    {
        "đ": "d", "ð": "d", "ł": "w", "ə": "e", "ı": "i", "ø": "oe",
        "þ": "th", "æ": "ae", "œ": "oe", "ŋ": "ng", "č": "ch", "ć": "ch",
        "š": "sh", "ž": "zh", "ş": "sh", "ç": "s", "ñ": "ny", "ğ": "g",
    }
)


_CHO = {
    "g": 0, "k": 15, "n": 2, "d": 3, "t": 16, "r": 5, "l": 5, "m": 6,
    "b": 7, "p": 17, "s": 9, "sh": 9, "z": 12, "zh": 12, "j": 12,
    "ch": 14, "h": 18, "f": 17, "v": 7, "w": 11, "y": 11, "ng": 11,
    "th": 9, "kh": 15, "ts": 14, "q": 15, "x": 15, "c": 15,
}
_JUNG = {
    "a": 0, "ae": 1, "ya": 2, "yae": 3, "eo": 4, "e": 5, "yeo": 6,
    "ye": 7, "o": 8, "wa": 9, "wae": 10, "oe": 11, "yo": 12, "u": 13,
    "wo": 14, "we": 15, "wi": 16, "yu": 17, "eu": 18, "ui": 19, "i": 20,
}
_JONG = {
    "g": 1, "k": 1, "kh": 1, "n": 4, "d": 7, "t": 7, "r": 8, "l": 8,
    "m": 16, "b": 17, "p": 17, "f": 17, "ng": 21,
}


def _key(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").casefold()
    text = text.translate(_KEY_COMPATIBILITY_TRANSLATION)
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.replace("’", "'").replace("‐", "-").replace("‑", "-")
    return re.sub(r"\s+", " ", text).strip()


def _language_for(nationality: str) -> str:
    key = _key(nationality)
    if key in _LANGUAGE_BY_NATIONALITY:
        return _LANGUAGE_BY_NATIONALITY[key]
    # FM exports occasionally append a region or a second nationality.
    for separator in ("/", ",", ";", " ("):
        if separator in key:
            first = key.split(separator, 1)[0].strip()
            if first in _LANGUAGE_BY_NATIONALITY:
                return _LANGUAGE_BY_NATIONALITY[first]
    return "generic"


def _is_hangul_letter(char: str) -> bool:
    return "가" <= char <= "힣" or "ㄱ" <= char <= "ㅎ" or "ㅏ" <= char <= "ㅣ"


def _all_name_letters_are_hangul(value: str) -> bool:
    letters = [char for char in value if char.isalpha()]
    return bool(letters) and all(_is_hangul_letter(char) for char in letters)


def _split_name(value: str) -> List[Tuple[bool, str]]:
    """Split into alphabetic tokens and exact separators without losing punctuation."""

    if not value:
        return []
    chunks: List[Tuple[bool, str]] = []
    current = value[0]
    alpha = value[0].isalpha()
    for char in value[1:]:
        char_alpha = char.isalpha()
        if char_alpha == alpha:
            current += char
        else:
            chunks.append((alpha, current))
            current = char
            alpha = char_alpha
    chunks.append((alpha, current))
    return chunks


def _prepare_roman(token: str, language: str) -> str:
    text = unicodedata.normalize("NFC", token).casefold().translate(_CYRILLIC_TO_LATIN)
    if language == "portuguese":
        text = text.replace("ão", "ang").replace("õe", "oeng").replace("nh", "ny")
        text = text.replace("lh", "ly").replace("ç", "s")
        text = re.sub(r"g(?=[ei])", "zh", text)
        text = text.replace("j", "zh").replace("ch", "sh")
        text = re.sub(r"c(?=[ei])", "s", text)
    elif language == "spanish":
        text = text.replace("ñ", "ny").replace("ll", "y").replace("ch", "ch")
        text = re.sub(r"gu(?=[ei])", "g", text)
        text = re.sub(r"g(?=[ei])", "h", text)
        text = text.replace("j", "h").replace("qu", "k").replace("v", "b")
        text = re.sub(r"c(?=[ei])", "s", text).replace("z", "s")
    elif language == "french":
        text = text.replace("eaux", "o").replace("eau", "o").replace("au", "o")
        text = text.replace("ou", "u").replace("oi", "wa").replace("gn", "ny")
        text = text.replace("ph", "f").replace("ch", "sh").replace("j", "zh")
        text = re.sub(r"g(?=[ei])", "zh", text)
        text = re.sub(r"c(?=[ei])", "s", text)
        text = re.sub(r"(ent|es|s|t|d|x|z|p)$", "", text)
    elif language == "german":
        text = text.replace("tsch", "t§").replace("sch", "§").replace("ch", "kh")
        text = text.replace("t§", "ch").replace("§", "sh")
        text = text.replace("ei", "ai").replace("ie", "i").replace("eu", "oi")
        text = text.replace("äu", "oi").replace("w", "v").replace("z", "ts")
        text = text.replace("j", "y").replace("ß", "ss")
        text = re.sub(r"^(sp|st)", lambda match: "sh" + match.group(0)[1], text)
    elif language == "italian":
        text = text.replace("gli", "ly").replace("gn", "ny")
        text = re.sub(r"sc(?=[ei])", "sh", text)
        text = re.sub(r"ch(?=[ei])", "k", text)
        text = re.sub(r"gh(?=[ei])", "g", text)
        text = re.sub(r"c(?=[ei])", "ch", text)
        text = re.sub(r"g(?=[ei])", "j", text).replace("qu", "kw")
    elif language == "dutch":
        text = text.replace("ij", "ei").replace("oe", "u").replace("ui", "oei")
        text = text.replace("sch", "skh").replace("ch", "kh").replace("j", "y")
        text = text.replace("w", "v")
    elif language == "slavic":
        text = text.replace("ch", "kh").replace("szcz", "shch").replace("sz", "sh")
        text = text.replace("cz", "ch").replace("rz", "zh").replace("ž", "zh")
        text = text.replace("š", "sh").replace("č", "ch").replace("ć", "ch")
        text = text.replace("ł", "w").replace("j", "y").replace("c", "ts")
    elif language == "nordic":
        text = text.replace("skj", "sh").replace("sj", "sh").replace("kj", "sh")
        text = text.replace("j", "y").replace("å", "o").replace("ø", "oe")
        text = text.replace("æ", "ae")
    elif language == "turkish":
        text = text.replace("ç", "ch").replace("ş", "sh").replace("ğ", "")
        text = text.replace("ı", "i").replace("j", "zh").replace("c", "j")
    elif language == "japanese":
        text = text.replace("shi", "si").replace("chi", "chi").replace("tsu", "su")
        text = text.replace("fu", "hu").replace("ji", "ji")
    elif language == "chinese":
        text = text.replace("q", "ch").replace("x", "sh").replace("zh", "j")
    else:
        text = text.replace("tch", "ch").replace("ph", "f").replace("ck", "k")
        text = text.replace("qu", "kw")
        text = re.sub(r"c(?=[eiy])", "s", text)
        text = re.sub(r"g(?=[eiy])", "j", text)
        text = text.replace("x", "ks")
        if language == "english":
            text = re.sub(r"tion", "shon", text)
            text = re.sub(r"e$", "", text) if not text.endswith(("le", "ee")) else text

    # Fold letters which Unicode NFKD leaves intact.  Language branches above
    # consume spelling-sensitive forms first (Spanish ñ, Turkish ç/ş/ğ,
    # Slavic č/ć/š/ž/ł), so this table is a safe fallback for mixed-origin names.
    text = text.translate(_ROMAN_COMPATIBILITY_TRANSLATION)

    # Remaining accents are treated as their base spelling.  Repeated Latin
    # consonants generally represent one sound in Korean loanword spelling.
    text = unicodedata.normalize("NFKD", text)
    text = "".join(char for char in text if not unicodedata.combining(char))
    # At this point a literal ``ch`` is already a digraph.  Every other c is a
    # hard c; soft-c cases were handled in the relevant language branch.
    text = re.sub(r"c(?!h)", "k", text)
    return re.sub(r"([bcdfghjklmnpqrstvwxyz])\1+", r"\1", text)


def _phonemes(text: str) -> Optional[List[Tuple[str, str]]]:
    if not text or not re.fullmatch(r"[a-z]+", text):
        return None

    result: List[Tuple[str, str]] = []
    index = 0
    consonant_patterns = ("shch", "ch", "sh", "zh", "kh", "th", "ts", "ng")
    compound_vowels = {
        "yae": "yae", "yeo": "yeo", "wae": "wae", "nya": "ya", "nye": "ye",
        "nyi": "i", "nyo": "yo", "nyu": "yu", "lya": "ya", "lye": "ye",
        "lyi": "i", "lyo": "yo", "lyu": "yu", "ya": "ya", "ye": "ye",
        "yo": "yo", "yu": "yu", "wa": "wa", "we": "we", "wi": "wi",
        "wo": "wo", "ae": "ae", "oe": "oe", "ui": "ui",
    }
    while index < len(text):
        matched = False
        for pattern in ("nya", "nye", "nyi", "nyo", "nyu", "lya", "lye", "lyi", "lyo", "lyu"):
            if text.startswith(pattern, index):
                result.append(("c", "n" if pattern[0] == "n" else "l"))
                result.append(("v", compound_vowels[pattern]))
                index += len(pattern)
                matched = True
                break
        if matched:
            continue
        for pattern in consonant_patterns:
            if text.startswith(pattern, index):
                result.append(("c", "sh" if pattern == "shch" else pattern))
                if pattern == "shch":
                    result.append(("c", "ch"))
                index += len(pattern)
                matched = True
                break
        if matched:
            continue
        for pattern in sorted(compound_vowels, key=len, reverse=True):
            if text.startswith(pattern, index):
                result.append(("v", compound_vowels[pattern]))
                index += len(pattern)
                matched = True
                break
        if matched:
            continue
        if text.startswith(("ee", "ea"), index):
            result.append(("v", "i"))
            index += 2
            continue
        if text.startswith("oo", index):
            result.append(("v", "u"))
            index += 2
            continue
        if text.startswith("ei", index):
            result.extend((("v", "e"), ("v", "i")))
            index += 2
            continue
        if text.startswith("ai", index):
            result.extend((("v", "a"), ("v", "i")))
            index += 2
            continue
        if text.startswith("au", index):
            result.extend((("v", "a"), ("v", "u")))
            index += 2
            continue
        if text.startswith("oi", index):
            result.extend((("v", "o"), ("v", "i")))
            index += 2
            continue
        char = text[index]
        if char in "aeiou":
            result.append(("v", {"a": "a", "e": "e", "i": "i", "o": "o", "u": "u"}[char]))
        elif char == "y":
            result.append(("v", "i") if index == len(text) - 1 else ("c", "y"))
        elif char in _CHO:
            result.append(("c", char))
        else:
            return None
        index += 1
    return result


def _syllable(onset: str, vowel: str, coda: Optional[str] = None) -> str:
    cho = _CHO.get(onset, 11)
    jung = _JUNG[vowel]
    jong = _JONG.get(coda or "", 0)
    return chr(0xAC00 + (cho * 21 + jung) * 28 + jong)


def _compose_hangul(phonemes: Sequence[Tuple[str, str]]) -> str:
    output: List[str] = []
    index = 0
    while index < len(phonemes):
        leading: List[str] = []
        while index < len(phonemes) and phonemes[index][0] == "c":
            leading.append(phonemes[index][1])
            index += 1

        if index >= len(phonemes):
            if output and leading and leading[0] in _JONG:
                # The previous syllable is already composed, so a final-only
                # cluster is rendered as readable epenthetic syllables here.
                output.extend(_syllable(item, "eu") for item in leading)
            else:
                output.extend(_syllable(item, "eu") for item in leading)
            break

        for extra in leading[:-1]:
            output.append(_syllable(extra, "eu"))
        onset = leading[-1] if leading else "ng"
        vowel = phonemes[index][1]
        index += 1

        following: List[str] = []
        probe = index
        while probe < len(phonemes) and phonemes[probe][0] == "c":
            following.append(phonemes[probe][1])
            probe += 1
        has_later_vowel = probe < len(phonemes)
        coda: Optional[str] = None
        if following:
            if not has_later_vowel and following[0] in _JONG:
                coda = following.pop(0)
                index += 1
            elif has_later_vowel and len(following) >= 2 and following[0] in _JONG:
                coda = following[0]
                index += 1
        output.append(_syllable(onset, vowel, coda))
    return "".join(output)


class KoreanNameKoreanizer:
    """Offline transliterator with injectable local exception dictionaries.

    ``token_overrides`` and ``full_name_overrides`` are useful for a persistent
    SQLite dictionary learned from the user's own FM installation.  Override
    keys are accent-insensitive and case-insensitive.
    """

    def __init__(
        self,
        *,
        token_overrides: Optional[Mapping[str, str]] = None,
        full_name_overrides: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._token_overrides = {_key(key): value for key, value in (token_overrides or {}).items()}
        self._full_name_overrides = {
            _key(key): value for key, value in (full_name_overrides or {}).items()
        }

    def koreanize(
        self,
        original_name: str = "",
        first_name: str = "",
        surname: str = "",
        nationality: str = "",
    ) -> KoreanizationResult:
        """Return a deterministic suggestion for one generated player.

        The exported full name wins when supplied.  Otherwise ``first_name`` and
        ``surname`` are joined, which mirrors FM's separate name-pool fields.
        """

        selected = unicodedata.normalize("NFC", (original_name or "").strip())
        if not selected:
            selected = " ".join(
                part.strip() for part in (first_name or "", surname or "") if part.strip()
            )
        language = _language_for(nationality)
        if not selected:
            return KoreanizationResult("", "", 0.0, "missing_name", language)
        if _all_name_letters_are_hangul(selected):
            return KoreanizationResult(selected, selected, 1.0, "already_korean", language)

        full_key = _key(selected)
        if full_key in self._full_name_overrides:
            return KoreanizationResult(
                selected, self._full_name_overrides[full_key], 1.0, "user_full_dictionary", language
            )
        exception = _FULL_NAME_EXCEPTIONS.get((full_key, language))
        if exception:
            return KoreanizationResult(selected, exception, 0.99, "full_dictionary", language)

        chunks = _split_name(selected)
        rendered: List[str] = []
        sources: List[str] = []
        weighted_confidence = 0.0
        weight_total = 0
        untranslated: List[str] = []
        for is_alpha, value in chunks:
            if not is_alpha:
                rendered.append(value)
                continue
            korean, confidence, source = self._koreanize_token(value, language)
            rendered.append(korean)
            sources.append(source)
            weight = max(1, len(value))
            weighted_confidence += confidence * weight
            weight_total += weight
            if source == "untranslated":
                untranslated.append(value)

        korean_name = "".join(rendered)
        confidence = round(weighted_confidence / weight_total, 3) if weight_total else 0.0
        unique_sources = sorted(set(sources))
        if untranslated:
            source = "partial"
        elif len(unique_sources) == 1:
            source = unique_sources[0]
        else:
            source = "mixed:" + "+".join(unique_sources)
        return KoreanizationResult(
            selected,
            korean_name,
            confidence,
            source,
            language,
            tuple(untranslated),
        )

    def _koreanize_token(self, token: str, language: str) -> Tuple[str, float, str]:
        if _all_name_letters_are_hangul(token):
            return token, 1.0, "already_korean"
        key = _key(token)
        if key in self._token_overrides:
            return self._token_overrides[key], 1.0, "user_token_dictionary"
        language_tokens = _LANGUAGE_TOKENS.get(language, {})
        if key in language_tokens:
            return language_tokens[key], 0.98, "language_token_dictionary"
        if key in _GLOBAL_TOKENS:
            return _GLOBAL_TOKENS[key], 0.96, "token_dictionary"
        if key in _PREFIXES.get(language, {}):
            return _PREFIXES[language][key], 0.96, "prefix_dictionary"
        if key in _PREFIXES["generic"]:
            return _PREFIXES["generic"][key], 0.94, "prefix_dictionary"

        prepared = _prepare_roman(token, language)
        phonemes = _phonemes(prepared)
        if not phonemes:
            return token, 0.1, "untranslated"
        output = _compose_hangul(phonemes)
        if not output:
            return token, 0.1, "untranslated"
        confidence = 0.72 if language != "generic" else 0.58
        return output, confidence, "rule:" + language
