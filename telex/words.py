import re

VOWELS = "аеёиоуыэюя"
HEAD = re.compile(f"[^{VOWELS}]*[{VOWELS}]")
# The endings are those of the Snowball stemmer for Russian: https://snowballstem.org/algorithms/russian/stemmer.html
GERUND = re.compile("(?:[иы]в(?:ши(?:сь)?)?|(?<=[ая])в(?:ши(?:сь)?)?)$")
ITSELF = re.compile("с[яь]$")
ADJECTIVE = re.compile("(?:ее|ие|ые|ое|ими|ыми|ей|ий|ый|ой|ем|им|ым|ом|его|ого|ему|ому|их|ых|ую|юю|ая|яя|ою|ею)$")
PARTICIPLE = re.compile("(?:ивш|ывш|ующ|(?<=[ая])(?:ем|нн|вш|ющ|щ))$")
VERB = re.compile("(?:ила|ыла|ена|ейте|уйте|ите|или|ыли|ей|уй|ил|ыл|им|ым|ен|ило|ыло|ено|ят|ует|уют|ит|ыт|ены|ить|ыть|ишь|ую|ю"
                  "|(?<=[ая])(?:ла|на|ете|йте|ли|й|л|ем|н|ло|но|ет|ют|ны|ть|ешь|нно))$")
NOUN = re.compile("(?:иями|ями|ами|ией|иям|ием|иях|ев|ов|ие|ье|еи|ии|ей|ой|ий|ям|ем|ам|ом|ах|ях|ию|ью|ия|ья"
                  "|[аеийоуыьюя])$")
QUALITY = re.compile(f"(?<=[^{VOWELS}])ость?$")
LAST = re.compile("(?:(?:ейше?)?(?<=н)н|ейше?|ь)$")
MANY = re.compile("(?<=[^sui])s$|(?<=i)es$")
ENGLISH = re.compile("(?:ied|ing|ed|er|est|ly|[eiy])$")
_EN_VOWELS = frozenset("aeiouy")


def root(word: str) -> str:
    if "a" <= word[:1] <= "z":
        return english(word)
    head = HEAD.match(word)
    if not head:
        return word
    keep, rest = head[0], word[head.end():]
    cut = GERUND.sub("", rest)
    if cut == rest:
        rest = ITSELF.sub("", rest)
        cut = ADJECTIVE.sub("", rest)
        if cut != rest:
            cut = PARTICIPLE.sub("", cut)
        else:
            cut = VERB.sub("", rest)
            if cut == rest:
                cut = NOUN.sub("", rest)
    cut = LAST.sub("", QUALITY.sub("", cut.removesuffix("и")))
    return keep + cut


def english(word: str) -> str:
    if len(word) > 3 and word[-1] == "s":
        if word.endswith("ies"):
            one = word[:-2]
        elif word[-2] not in "sui":
            one = word[:-1]
        else:
            one = word
    else:
        one = word
    if one.endswith(("ied", "ing", "est")):
        cut = one[:-3]
    elif one.endswith(("ed", "er", "ly")):
        cut = one[:-2]
    elif one and one[-1] in "eiy":
        cut = one[:-1]
    else:
        return one
    if len(cut) < 3 or _EN_VOWELS.isdisjoint(cut):
        return one
    if len(one) - len(cut) > 1 and cut[-1] == cut[-2] and cut[-1] not in "aeiouls":
        return cut[:-1]
    return cut
