"""Vocabulário personalizado: dica fonética para motores de voz e correção pós-transcrição.

Combina duas camadas complementares sem dependências externas:
1. Preventiva: injeta termos cadastrados no prompt/instrução do motor (Groq Whisper,
   faster-whisper local e Google Gemini) para melhorar o reconhecimento direto do áudio.
2. Corretiva: aplica substituição determinística por palavra inteira (case-insensitive
   e tolerante a acentos) em uma única passada de regex sobre o texto transcrito.
"""
import copy
import re
import unicodedata


DEFAULT_VOCABULARY = [
    {"term": "Prytter", "aliases": ["prater", "priter", "praiter", "preiter", "reiter"]},
    {"term": "Gleibson", "aliases": ["gleson", "gleison", "gleyson"]},
    {"term": "Moove", "aliases": ["movie", "muvio", "muvi"]},
    {"term": "Claude", "aliases": ["cloud"]},
    {"term": "Ajinomoto", "aliases": ["ginomoto", "aginomoto", "gino moto", "agir no mundo"]},
]

# Mapeamento de letras base para variantes acentuadas comuns (PT/EN/ES/FR/DE/IT).
_ACCENT_CLASSES = {
    "a": "[aáàâãäå]",
    "e": "[eéèêë]",
    "i": "[iíìîï]",
    "o": "[oóòôõö]",
    "u": "[uúùûü]",
    "c": "[cç]",
    "n": "[nñ]",
    "y": "[yýÿ]",
}


def default_vocabulary() -> list:
    """Retorna uma cópia independente dos termos padrão pré-configurados."""
    return copy.deepcopy(DEFAULT_VOCABULARY)


def _clean_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def fold_text(value: str) -> str:
    """Normaliza para comparação: remove acentos, colapsa espaços e reduz para minúsculas."""
    cleaned = _clean_text(value)
    if not cleaned:
        return ""
    nfd = unicodedata.normalize("NFD", cleaned)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return stripped.casefold()


def parse_aliases(raw) -> list:
    """Converte string separada por vírgula/ponto-e-vírgula/linha ou lista em aliases limpos."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,;\n]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for item in raw:
            if isinstance(item, str):
                parts.extend(re.split(r"[,;\n]+", item))
            elif item is not None:
                parts.append(str(item))
    else:
        parts = [str(raw)]

    aliases = []
    seen = set()
    for part in parts:
        cleaned = _clean_text(part)
        if not cleaned:
            continue
        key = fold_text(cleaned)
        if key and key not in seen:
            seen.add(key)
            aliases.append(cleaned)
    return aliases


def normalize_vocabulary(entries) -> list:
    """Normaliza e deduplica a lista de termos do vocabulário.

    Cada item resultante tem o formato ``{"term": str, "aliases": list[str]}``.
    """
    if not isinstance(entries, (list, tuple)):
        return []

    normalized = []
    by_term = {}
    for entry in entries:
        if isinstance(entry, str):
            term = _clean_text(entry)
            raw_aliases = []
        elif isinstance(entry, dict):
            term = _clean_text(entry.get("term", ""))
            raw_aliases = entry.get("aliases", [])
        else:
            continue

        if not term:
            continue

        term_key = fold_text(term)
        aliases = [a for a in parse_aliases(raw_aliases) if fold_text(a) != term_key]

        if term_key in by_term:
            existing = by_term[term_key]
            existing["term"] = term
            existing_keys = {fold_text(a) for a in existing["aliases"]}
            for alias in aliases:
                alias_key = fold_text(alias)
                if alias_key not in existing_keys:
                    existing["aliases"].append(alias)
                    existing_keys.add(alias_key)
        else:
            item = {"term": term, "aliases": aliases}
            by_term[term_key] = item
            normalized.append(item)

    return normalized


def _pattern_for_phrase(phrase: str) -> str:
    """Constrói regex tolerante a acentos e variações de espaço para um termo/alias."""
    folded = fold_text(phrase)
    parts = []
    for ch in folded:
        if ch == " ":
            parts.append(r"\s+")
        elif ch in _ACCENT_CLASSES:
            parts.append(_ACCENT_CLASSES[ch])
        else:
            parts.append(re.escape(ch))
    return "".join(parts)


def _match_case(matched: str, replacement: str) -> str:
    """Preserva caixa do termo quando ele tem maiúsculas próprias; caso contrário acompanha a origem."""
    if any(ch.isupper() for ch in replacement):
        return replacement
    if matched.isupper() and len(matched) > 1:
        return replacement.upper()
    if matched[:1].isupper():
        return replacement[:1].upper() + replacement[1:]
    return replacement


class VocabularyFilter:
    """Filtro compilado (regex de passada única + geradores de prompt) para o vocabulário."""

    def __init__(self, entries=None, enabled: bool = True):
        self.enabled = bool(enabled)
        self.entries = normalize_vocabulary(entries)
        self._lookup = {}
        self._regex = None
        if self.enabled and self.entries:
            self._compile()

    def _compile(self):
        # 1. Aliases explícitos têm prioridade (primeira regra vence em caso de conflito).
        # 2. O próprio termo dobrado é adicionado como normalização de caixa/acento
        #    (ex.: "prytter" -> "Prytter") somente se nenhum alias explícito reivindicou a chave.
        candidates = {}
        for entry in self.entries:
            term = entry["term"]
            for alias in entry["aliases"]:
                alias_key = fold_text(alias)
                if alias_key and alias_key not in candidates:
                    candidates[alias_key] = term
        for entry in self.entries:
            term = entry["term"]
            term_key = fold_text(term)
            if term_key and term != term_key:
                candidates.setdefault(term_key, term)

        if not candidates:
            return

        self._lookup = candidates
        # Ordena do mais longo para o mais curto para priorizar expressões compostas.
        ordered_keys = sorted(candidates.keys(), key=len, reverse=True)
        alternation = "|".join(_pattern_for_phrase(k) for k in ordered_keys)
        self._regex = re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE | re.UNICODE)

    @property
    def active(self) -> bool:
        return self.enabled and bool(self.entries)

    def apply(self, text: str) -> str:
        """Aplica as substituições determinísticas sobre o texto transcrito."""
        if not text or not self._regex:
            return text or ""
        normalized_text = unicodedata.normalize("NFC", text)

        def _replace(match):
            matched = match.group(0)
            target = self._lookup.get(fold_text(matched))
            if target is None:
                return matched
            return _match_case(matched, target)

        return self._regex.sub(_replace, normalized_text)

    def whisper_prompt(self, base_prompt: str, max_chars: int = 450) -> str:
        """Anexa os termos corretos ao prompt do Whisper (Groq / faster-whisper)."""
        if not self.active:
            return base_prompt
        prefix = f"{base_prompt.rstrip()} Vocabulário: " if base_prompt else "Vocabulário: "
        chosen = []
        current_len = len(prefix) + 1  # inclui ponto final
        for entry in self.entries:
            term = entry["term"]
            extra = len(term) + (2 if chosen else 0)
            if current_len + extra > max_chars:
                break
            chosen.append(term)
            current_len += extra
        if not chosen:
            return base_prompt
        return f"{prefix}{', '.join(chosen)}."

    def gemini_instruction(self, base_instruction: str, max_terms: int = 80) -> str:
        """Anexa diretriz de vocabulário prioritário à instrução do Google Gemini."""
        if not self.active:
            return base_instruction
        items = []
        for entry in self.entries[:max_terms]:
            term = entry["term"]
            aliases = entry["aliases"][:4]
            if aliases:
                items.append(f"{term} (pode soar como: {', '.join(aliases)})")
            else:
                items.append(term)
        if not items:
            return base_instruction
        directive = (
            "\nVocabulário prioritário do usuário — quando ouvir estes nomes, marcas ou "
            f"sons parecidos, use exatamente esta grafia: {'; '.join(items)}."
        )
        return f"{base_instruction.rstrip()}{directive}"


def apply_vocabulary(text: str, entries, enabled: bool = True) -> str:
    return VocabularyFilter(entries, enabled=enabled).apply(text)


def build_whisper_prompt(base_prompt: str, entries, enabled: bool = True, max_chars: int = 450) -> str:
    return VocabularyFilter(entries, enabled=enabled).whisper_prompt(base_prompt, max_chars=max_chars)


def build_gemini_instruction(base_instruction: str, entries, enabled: bool = True, max_terms: int = 80) -> str:
    return VocabularyFilter(entries, enabled=enabled).gemini_instruction(base_instruction, max_terms=max_terms)
