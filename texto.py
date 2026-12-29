"""
Contrapeso · Tratamiento del texto ajeno antes de mostrárselo a un modelo (ASILO: aislamiento).

Uso:
    from texto import delimitar, quitar_invisibles
"""
import re
import unicodedata

# A. Todo '<' (y sus variantes Unicode), salvo el de una comparación numérica: 'ETH < 2000', '<= $3k'.
ABRE_ETIQUETA = re.compile(r"[<\uFF1C\uFE64](?!=?\s*[$€]?\d)")


# A. Invisibles que no son de categoría Cf: unión de grafemas, rellenos hangul y jemer,
# selectores de variación y reservados que Unicode manda ignorar (Default_Ignorable_Code_Point).
OTROS_INVISIBLES = re.compile(
    "[\u034F\u115F\u1160\u17B4\u17B5\u180B-\u180F\u2065\u3164\uFE00-\uFE0F\uFFA0\uFFF0-\uFFF8"
    "\U000E0000-\U000E0FFF]")


def quitar_invisibles(texto: str, reemplazo: str = "") -> str:
    """Quita los caracteres que no se ven, como el espacio de ancho cero: parten una palabra o una
    etiqueta y así esquivan las reglas. Con `reemplazo` se cambian en vez de quitarse."""
    return "".join(reemplazo if unicodedata.category(c) == "Cf" else c
                   for c in OTROS_INVISIBLES.sub(reemplazo, texto))


def delimitar(etiqueta: str, texto: str) -> str:
    """Encierra un dato en <etiqueta> sin que su contenido pueda abrir ni cerrar etiquetas."""
    return f"<{etiqueta}>{ABRE_ETIQUETA.sub('‹', quitar_invisibles(texto))}</{etiqueta}>"
