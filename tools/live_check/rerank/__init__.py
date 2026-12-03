"""Live Check: the number-and-language rerank stage (plan 21, after the picture search).

readers.py      the interface (LanguageGuess, NumberRead) every reader fills
rerank.py       the rule: reorder the picture model's top-20 using the language and number read
cardcorpus.py   today's readers: CardCorpus's Apache-2.0 language classifier and number reader
measure.py      benchmark: read the tuning / held-back looks once, then score the rerank
"""
