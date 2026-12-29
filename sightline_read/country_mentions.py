"""
Which countries a sentence names, for checks where the wrong country would be a wrong answer.

Besides the English names of sitrep.countries it knows common abbreviations,
nationality adjectives, and French, Spanish and Turkish names of countries with
humanitarian operations. The list is not complete: a caller must not read an
empty result as "no country is named" when a wrong guess would matter more than
no answer.
"""

from __future__ import annotations

import re
from functools import lru_cache

# ISO3 -> other names and adjectives, split on "|". Adjectives count as naming the country.
_OTHER_NAMES = {
    "AFG": "Afghan|Afghans|Afganistan|Afgan",
    "BDI": "Burundian|Burundais",
    "BFA": "Burkina|Burkinabe|Burkinabè",
    "BGD": "Bangladeshi|Bangladesch|Bangladeş",
    "CAF": "Central African|Centrafrique|République centrafricaine|Orta Afrika Cumhuriyeti|República Centroafricana",
    "CMR": "Cameroonian|Cameroun|Camerounais|Kamerun|Camerún",
    "COD": "Democratic Republic of Congo|DR Congo|D.R. Congo|Congolese|RD Congo|"
    "République démocratique du Congo|Congolais|Demokratik Kongo Cumhuriyeti|República Democrática del Congo",
    "COL": "Colombian|Colombie|Kolombiya",
    "CUB": "Cuban|Küba",
    "DJI": "Djiboutian|Cibuti",
    "DZA": "Algerian|Algérie|Cezayir|Argelia",
    "ECU": "Ecuadorian|Équateur|Ekvador",
    "EGY": "Egyptian|Égypte|Mısır|Egipto",
    "ERI": "Eritrean|Érythrée|Eritre",
    "ETH": "Ethiopian|Éthiopie|Etiyopya|Etiopía",
    "GTM": "Guatemalan|Guatémala",
    "HND": "Honduran",
    "HTI": "Haitian|Haïti|Haití",
    "IDN": "Indonesian|Indonésie|Endonezya",
    "IND": "Indian|Inde|Hindistan",
    "IRN": "Iranian|İran",
    "IRQ": "Iraqi|Irak",
    "ISR": "Israeli|Israël|İsrail",
    "JOR": "Jordanian|Jordanie|Ürdün|Jordania",
    "KEN": "Kenyan",
    "LBN": "Lebanese|Liban|Lübnan|Líbano",
    "LBY": "Libyan|Libye|Libia",
    "LKA": "Sri Lankan",
    "MAR": "Moroccan|Maroc|Fas|Marruecos",
    "MDG": "Malagasy|Madagaskar",
    "MLI": "Malian|Malien",
    "MMR": "Burma|Burmese|Birmanie|Myanmarese",
    "MOZ": "Mozambican|Mozambik",
    "MRT": "Mauritanian|Mauritanie|Moritanya",
    "MWI": "Malawian",
    "MEX": "Mexican|Mexique|Meksika|México",
    "NER": "Nigerien|Nigérien|Nijer|Níger",
    "NGA": "Nigerian|Nigéria|Nijerya",
    "NPL": "Nepali|Nepalese|Népal",
    "PAK": "Pakistani",
    "PER": "Peruvian|Pérou|Perú",
    "PHL": "Philippine|Filipino|Filipinler|Filipinas",
    "PSE": "Palestinian|Gaza|Gaza Strip|West Bank|Gazze|Filistin|Cisjordanie|Batı Şeria|Palestina",
    "RUS": "Russian|Russie|Rusya",
    "RWA": "Rwandan|Rwandais",
    "SDN": "Sudanese|Soudan|Soudanais|Sudán",
    "SLV": "Salvadoran|Salvador",
    "SOM": "Somali|Somalie|Somalí|Somalili",
    "SSD": "South Sudanese|Soudan du Sud|Sud-Soudan|Güney Sudan|Sudán del Sur",
    "SYR": "Syrian|Syrie|Suriye|Suriyeli|Siria",
    "TCD": "Chadian|Tchad|Tchadien|Çad",
    "TUR": "Turkish|Turquie|Turquía",
    "TZA": "Tanzanian|Tanzanie|Tanzanya",
    "UGA": "Ugandan|Ouganda",
    "UKR": "Ukrainian|Ukrayna|Ucrania",
    "VEN": "Venezuelan|Vénézuela",
    "YEM": "Yemeni|Yémen",
    "ZMB": "Zambian|Zambie|Zambiya",
    "ZWE": "Zimbabwean",
}
# Read in capitals only: "car" and "us" are words. "US" is left out, it also stands in "US dollars".
_ABBREVIATIONS = {
    "DRC": "COD",
    "RDC": "COD",
    "CAR": "CAF",
    "RCA": "CAF",
    "UAE": "ARE",
    "UK": "GBR",
    "OPT": "PSE",
    "oPt": "PSE",
}


@lru_cache(maxsize=1)
def _names() -> tuple[dict[str, str], re.Pattern[str]]:
    from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_ALIASES

    codes = {name.lower(): code for name, code in _COUNTRY_TO_ISO3.items()}
    for official, common in COUNTRY_ALIASES.items():
        code = codes.get(official.lower()) or codes.get(common.lower())
        if code:
            codes.setdefault(official.lower(), code)
            codes.setdefault(common.lower(), code)
    for code, names in _OTHER_NAMES.items():
        for name in names.split("|"):
            codes.setdefault(name.lower(), code)
    ordered = sorted(codes, key=lambda name: (-len(name), name))
    # "Chad's" and "Çad'da" name the country too, so only a letter or digit may not follow.
    return codes, re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, ordered))})(?!\w)", re.IGNORECASE)


_ABBREVIATION = re.compile(rf"(?<!\w)(?:{'|'.join(_ABBREVIATIONS)})(?!\w)")


def named_countries(text: str) -> set[str]:
    """ISO3 codes of the countries named in a text."""
    codes, pattern = _names()
    found = {codes[name.lower()] for name in pattern.findall(text) if name.lower() in codes}
    return found | {_ABBREVIATIONS[name] for name in _ABBREVIATION.findall(text)}
