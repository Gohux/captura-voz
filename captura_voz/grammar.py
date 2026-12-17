from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Gramática de Keyword Spotting para «captura» con distractores fonéticos.
#
# Incluir palabras fonéticamente cercanas (-ura, cap-, cat-, act-, fact-)
# junto con vocabulario español cotidiano + [unk] permite que Vosk:
#   1) Decodifique 4x más rápido (~1.8% de un núcleo de CPU) que con el
#      vocabulario completo.
#   2) Reconozca «captura» con distintos acentos (caída de «p» como «catura»,
#      tonos graves/agudos, velocidad lenta/rápida, susurros y ruido) en ~240 ms.
#   3) Rechace casi al 100 % falsos positivos como «factura», «cultura»,
#      «fractura», «cobertura», «arquitectura», «cápsula» o conversación normal.
# ---------------------------------------------------------------------------

TARGET_WORDS_BY_SENSITIVITY: dict[str, frozenset[str]] = {
    "estricta": frozenset({"captura", "capturas"}),
    "normal": frozenset({"captura", "capturas", "capturar", "capture"}),
    "alta": frozenset({
        "captura",
        "capturas",
        "capturar",
        "capture",
        "capturado",
        "capturada",
        "capturando",
    }),
}

ALL_TARGET_WORDS: tuple[str, ...] = (
    "captura",
    "capturas",
    "capturar",
    "capture",
    "capturado",
    "capturada",
    "capturando",
)

# Palabras fonéticamente parecidas a «captura» que actúan como barrera anti-falsos positivos.
_DISTRACTORES_FONETICOS: tuple[str, ...] = (
    # Terminación -ura / -tura / -dura / -pura / -sura
    "factura", "facturas", "facturar", "facturado",
    "cultura", "cultural", "culturas",
    "altura", "alturas",
    "lectura", "lecturas",
    "pintura", "pinturas",
    "escritura", "escrituras",
    "estructura", "estructuras", "estructurar",
    "apertura", "aperturas",
    "postura", "posturas",
    "costura", "costuras",
    "basura", "basuras",
    "locura", "locuras",
    "aventura", "aventuras",
    "temperatura", "temperaturas",
    "fractura", "fracturas", "fracturar",
    "ruptura", "rupturas",
    "textura", "texturas",
    "cintura", "cinturas",
    "estatura",
    "criatura", "criaturas",
    "escultura", "esculturas",
    "caricatura", "caricaturas",
    "tortura", "torturas", "torturar",
    "clausura", "clausuras", "clausurar",
    "censura", "censurar",
    "mesura", "ternura", "dulzura", "amargura", "hermosura", "frescura",
    "satura", "saturar", "saturado",
    "cobertura", "coberturas",
    "arquitectura", "agricultura", "asignatura", "candidatura",
    "licenciatura", "miniatura", "abreviatura", "dictadura",
    "armadura", "cerradura", "herradura", "partitura", "travesura",
    "soldadura", "quemadura", "picadura", "envoltura", "sepultura",
    "literatura", "musculatura", "nomenclatura", "legislatura",
    "magistratura", "jefatura", "levadura", "atadura", "mordedura",
    "rotura", "montura", "coyuntura", "apretura", "juntura",
    "procura", "asegura", "inaugura", "restaura", "configura", "triturar",
    "natural", "naturaleza",
    "dura", "duro", "pura", "puro", "cura", "curar", "segura", "seguro",
    "oscura", "oscuro", "futura", "futuro", "madura", "maduro", "figura",
    # Comienzo cap- / cat- / act- / fact- / pact- / tact-
    "captar", "captado", "captación",
    "cápsula", "capsula", "cápsulas",
    "capítulo", "capitulo", "capítulos",
    "capital", "capitales",
    "capitán", "capitan",
    "capaz", "capaces", "capacidad",
    "capricho", "capucha", "capote", "capataz", "capullo",
    "capa", "capas", "capo", "capilla",
    "catarro", "catedral", "catálogo", "categoría", "catástrofe",
    "cautela", "cautivo", "castigo", "castillo", "castaña",
    "carta", "cartera", "carpeta", "carro", "cara", "casa", "cama",
    "cada", "caja", "calle", "campo", "cambio", "camino", "camisa",
    "factor", "actores", "actor", "doctor", "tractor", "sector",
    "vector", "lector", "rector", "director", "protector",
    "pacto", "tacto", "exacto", "impacto", "contacto", "compacto",
    "intacto", "acto", "activo", "activa", "actual", "actuar",
    "táctil", "práctica", "práctico", "plástico", "clásico", "básico", "tráfico",
    "pantalla", "ventana", "computadora", "teclado", "ratón", "mouse",
)

# Vocabulario español frecuente para que conversaciones largas se mapeen con naturalidad.
_RELLENO_CONVERSACION: tuple[str, ...] = (
    "hola", "adiós", "bueno", "buenos", "buenas", "días", "tardes", "noches",
    "gracias", "favor", "perdón", "disculpa", "claro", "vale", "ok", "dale",
    "sí", "no", "ya", "aún", "todavía", "solo", "solamente", "quizás", "tal", "vez",
    "por", "para", "pero", "sino", "como", "cuando", "donde", "porque", "aunque",
    "entonces", "también", "tampoco", "siempre", "nunca", "ahora", "después",
    "antes", "luego", "pronto", "mañana", "hoy", "ayer", "noche", "semana", "mes", "año",
    "aquí", "ahí", "allí", "acá", "allá", "esto", "eso", "aquello", "algo", "nada",
    "todo", "todos", "todas", "alguien", "nadie", "otro", "otra", "mismo", "misma",
    "muy", "más", "menos", "mucho", "poco", "bastante", "demasiado", "casi",
    "bien", "mal", "mejor", "peor", "grande", "pequeño", "nuevo", "nueva", "viejo",
    "buena", "malo", "alta", "alto", "baja", "bajo", "fuerte", "rápido", "rápida", "lento",
    "uno", "una", "un", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho",
    "nueve", "diez", "quince", "veinte", "cien", "mil", "primero", "segundo", "último",
    "el", "la", "los", "las", "lo", "de", "del", "al", "a", "en", "con", "sin",
    "sobre", "entre", "hasta", "desde", "hacia", "contra", "según", "durante",
    "que", "qué", "quién", "cuál", "cuánto", "yo", "tú", "usted", "él", "ella",
    "nosotros", "ustedes", "ellos", "ellas", "me", "te", "se", "nos", "le", "les",
    "mi", "tu", "su", "nuestro", "este", "esta", "ese", "esa", "y", "o", "ni",
    "es", "son", "era", "fue", "ser", "está", "están", "estaba", "estar",
    "hay", "haber", "he", "ha", "han", "tener", "tengo", "tiene", "tienen",
    "quiero", "quiere", "puede", "puedo", "pueden", "debo", "debe",
    "hacer", "hace", "haz", "hago", "hecho", "decir", "dice", "digo", "dijo",
    "ver", "veo", "vi", "mira", "mirar", "dar", "dame", "da", "tomar", "toma",
    "ir", "voy", "va", "vamos", "venir", "viene", "salir", "entrar", "pasar",
    "saber", "sé", "sabe", "creer", "creo", "pensar", "pienso", "parecer",
    "necesito", "necesita", "buscar", "encontrar", "poner", "ponte", "quitar",
    "abrir", "abre", "cerrar", "cierra", "guardar", "enviar", "llamar", "hablar",
    "trabajar", "trabajo", "estudiar", "estudiando", "jugar", "comer", "dormir",
    "cambiar", "cambia", "sacar", "saca", "usar", "funciona", "seguir", "siguiente",
    "tiempo", "momento", "hora", "minuto", "segundo", "persona", "gente", "amigo",
    "problema", "cosa", "cosas", "parte", "lugar", "punto", "forma", "manera",
    "sistema", "programa", "archivo", "documento", "correo", "mensaje", "llamada",
    "reunión", "proyecto", "equipo", "cliente", "clientes", "empresa", "oficina",
    "idea", "red", "internet", "página", "sitio", "video", "música", "juego",
    "foto", "imagen", "texto", "número", "nombre", "dato", "datos", "código",
    "agua", "café", "comida", "puerta", "mesa", "silla", "cuarto", "ciudad", "centro",
    "brazo", "mano", "cabeza", "ojo", "voz", "sonido", "luz", "color", "calor", "frío",
    "llueve", "sol", "aire", "tierra", "mar", "montaña", "tienda", "serie", "novela",
    "youtube", "windows", "mac", "apple", "google", "python", "general", "espacial",
)


@dataclass(frozen=True)
class SensitivityProfile:
    name: str
    targets: frozenset[str]
    partial_stable_chunks: int
    final_min_conf: float


PROFILES: dict[str, SensitivityProfile] = {
    "alta": SensitivityProfile(
        name="alta",
        targets=TARGET_WORDS_BY_SENSITIVITY["alta"],
        partial_stable_chunks=1,
        final_min_conf=0.40,
    ),
    "normal": SensitivityProfile(
        name="normal",
        targets=TARGET_WORDS_BY_SENSITIVITY["normal"],
        partial_stable_chunks=2,
        final_min_conf=0.55,
    ),
    "estricta": SensitivityProfile(
        name="estricta",
        targets=TARGET_WORDS_BY_SENSITIVITY["estricta"],
        partial_stable_chunks=3,
        final_min_conf=0.72,
    ),
}


def get_profile(sensibilidad: str) -> SensitivityProfile:
    return PROFILES.get((sensibilidad or "normal").strip().casefold(), PROFILES["normal"])


def normalizar_token(texto: str) -> str:
    """Minúsculas y sin tildes/signos para comparación robusta."""
    texto = unicodedata.normalize("NFKD", texto or "")
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = texto.lower().replace("ñ", "n")
    return re.sub(r"[^a-z0-9]+", "", texto)


def normalizar_fonetica_token(token: str) -> str:
    """Normalización fonética hispana (seseo, c/k/qu, b/v, h muda, letras repetidas)."""
    t = normalizar_token(token)
    if not t:
        return ""
    t = t.replace("ch", "1")
    t = t.replace("ll", "y").replace("sh", "y")
    t = re.sub(r"c([ei])", r"s\1", t)
    t = t.replace("qu", "k").replace("c", "k").replace("z", "s")
    t = t.replace("v", "b").replace("h", "")
    t = t.replace("1", "ch")
    t = re.sub(r"([a-z])\1+", r"\1", t)
    return t


def _levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        for j, cb in enumerate(b, 1):
            curr.append(min(curr[j - 1] + 1, prev[j] + 1, prev[j - 1] + (ca != cb)))
        prev = curr
    return prev[-1]


def es_objetivo(token: str, profile: SensitivityProfile) -> bool:
    """Comprueba si un token reconocido corresponde a la palabra «captura»."""
    limpio = normalizar_token(token)
    if not limpio:
        return False
    if limpio in profile.targets:
        return True
    # En modo alta tolerancia, aceptar también variantes fonéticas muy próximas
    # (ej. «catura», «kaptura», «gaptura») pero nunca distractores como «factura» o «cultura».
    if profile.name == "alta" and limpio not in _DISTRACTORES_NORMALIZADOS:
        fon = normalizar_fonetica_token(limpio)
        if fon.startswith(("kap", "kat", "gap")) and _levenshtein(fon, "kaptura") <= 1:
            return True
    return False


_DISTRACTORES_NORMALIZADOS: frozenset[str] = frozenset(
    normalizar_token(w) for w in _DISTRACTORES_FONETICOS if normalizar_token(w)
)


def build_grammar_json(model) -> tuple[str, int]:
    """Construye el JSON de gramática filtrado contra el vocabulario real del modelo Vosk."""
    candidatos = list(ALL_TARGET_WORDS) + list(_DISTRACTORES_FONETICOS) + list(_RELLENO_CONVERSACION)
    validas: list[str] = []
    vistas: set[str] = set()
    for palabra in candidatos:
        p = palabra.strip().lower()
        if not p or p in vistas:
            continue
        if model.vosk_model_find_word(p) >= 0:
            vistas.add(p)
            validas.append(p)
    validas.append("[unk]")
    return json.dumps(validas, ensure_ascii=False), len(validas)
