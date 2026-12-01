"""
Cuatro herramientas de sesión — a diferencia de web_context_tools.py y
menu_cache/sdk_tools.py (servidores construidos UNA sola vez a nivel de
módulo, sin estado propio de sesión), estas necesitan una
ConversationSession puntual — por eso build_conversation_tools_server(session)
es una fábrica que arma un servidor MCP nuevo por sesión, capturando esa
sesión por clausura (ver agent_service.build_options, que la llama una vez
por ConversationSession nueva):

- cerrar_conversacion: la skill la llama como última acción cuando una
  propuesta (real o de prueba) terminó. Antes de esto, "cerrar la
  conversación" no tenía ninguna señal explícita del lado del agente — la
  única forma de liberar el contexto acumulado (y dejar de pagar tokens
  por él en el siguiente mensaje) era esperar los 60 minutos de
  inactividad (SESSION_IDLE_MINUTES) o que el usuario le diera a "Nueva
  conversación" a mano. Con esta herramienta, la skill misma avisa en el
  momento exacto en que una propuesta terminó — recién ahí drain_messages
  (agent_service.py) le manda al navegador el aviso de cierre, y solo
  cuando el usuario lo confirma (o usa "Nueva conversación" en cualquier
  momento) se cierra de verdad la sesión — ver POST /chat/close en main.py.

- mostrar_reporte: muestra al usuario una tarjeta con el menú/reporte
  completo (el usuario no ve el razonamiento del agente ni los resultados
  de sus herramientas). La tarjeta la emite agent_service.drain_messages
  leyendo la llamada, no esta herramienta, para conservar el orden real.

- registrar_consumo_familiar: guarda en Semana_Insumo_Familiar lo que se
  pidió de consumo familiar (frutas) esa semana. Se hace por código porque
  como paso final de una lista larga el agente lo omitió varias semanas
  seguidas; es idempotente y no escribe nada en modo prueba.

- guardar_notas_de_prueba: SOLO funciona si session.test_mode es True (lo
  verifica ella misma, no depende de que el agente respete la skill) —
  guarda el resumen curado de una corrida de prueba como sub-página de la
  página fija TEST_NOTES_PARENT_PAGE_ID (ver notion_direct.py), nunca de
  una Semana real ni siquiera momentáneamente. Existe porque el bloqueo
  normal de escrituras a Notion en modo prueba (ver
  agent_service._make_web_can_use_tool) es deliberadamente total — bueno
  para no arriesgar nada por default, pero eso dejaba sin forma de probar
  de punta a punta la escritura de la sub-página de notas (la única pieza
  realmente nueva de esa parte del flujo) antes de confiarla a una semana
  real. Es una herramienta DISTINTA de las de Notion del agente (su nombre
  no contiene "notion"), así que el bloqueo de modo prueba ni la ve — el
  límite acá es el destino fijo hardcodeado, no un permiso genérico.
"""
import re

from claude_agent_sdk import create_sdk_mcp_server, tool

from .config import settings
from .menu_cache import queries
from .menu_cache.schema import get_connection
from .notion_direct import create_family_consumption_rows, create_test_notes_page



_LISTAS_COMPRAS = {"proveedor", "directa"}


def normalizar_compras(crudo) -> list[dict]:
    """Limpia el parámetro `compras` de mostrar_reporte: lista de
    {insumo, cantidad, lista: proveedor|directa, se_usa_en}. Descarta lo
    que no tenga nombre y normaliza `lista` (por defecto, proveedor)."""
    if not isinstance(crudo, list):
        return []
    salida = []
    for item in crudo:
        if not isinstance(item, dict):
            continue
        insumo = str(item.get("insumo") or "").strip()
        if not insumo:
            continue
        lista = str(item.get("lista") or "proveedor").strip().lower()
        if lista not in _LISTAS_COMPRAS:
            lista = "directa" if lista.startswith("direct") else "proveedor"
        salida.append(
            {
                "insumo": insumo,
                "cantidad": str(item.get("cantidad") or "").strip(),
                "lista": lista,
                "se_usa_en": str(item.get("se_usa_en") or "").strip(),
            }
        )
    return salida


def reporte_sin_compras_editables(args: dict) -> bool:
    """True si el reporte trae una lista de compras en el texto pero no la
    mandó estructurada en `compras` (la tarjeta no podría editarla). La usan
    la herramienta (para pedirle al agente que reenvíe) y drain_messages
    (para no mostrar esa versión)."""
    contenido = str(args.get("contenido") or "")
    if normalizar_compras(args.get("compras")):
        return False
    return bool(re.search(r"lista de compras|compra directa", contenido, re.IGNORECASE))


def build_conversation_tools_server(session):
    @tool(
        "cerrar_conversacion",
        (
            "Llámala UNA SOLA VEZ, como tu última acción, cuando esta "
            "conversación de propuesta-menu-semanal (real o de prueba) ya "
            "terminó — es decir, justo después de completar el paso 7 "
            "(Semana guardada + sub-página de notas creada) en una corrida "
            "real, o justo después de que el usuario confirme que una "
            "corrida de prueba puede darse por cerrada sin guardar nada. "
            "No la llames a mitad de la propuesta, ni si el usuario todavía "
            "puede querer seguir ajustando algo. `guardado=true` solo si "
            "de verdad se escribió en Notion en esta llamada — si estabas "
            "en modo prueba, o el usuario nunca llegó a confirmar el "
            "guardado, usa `guardado=false`. `motivo` es una frase muy "
            "corta para mostrarle al usuario (ej. 'Semana del 14 de "
            "septiembre guardada' o 'Prueba terminada, no se guardó "
            "nada')."
        ),
        {"guardado": bool, "motivo": str},
    )
    async def cerrar_conversacion(args: dict) -> dict:
        session.close_signal = {
            "guardado": bool(args.get("guardado")),
            "motivo": str(args.get("motivo") or ""),
        }
        return {
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Listo, quedó registrado el cierre de esta "
                        "conversación — no hace falta ninguna otra acción "
                        "de tu parte, el navegador se encarga de mostrar el "
                        "aviso correspondiente."
                    ),
                }
            ]
        }

    @tool(
        "guardar_notas_de_prueba",
        (
            "SOLO tiene sentido en modo prueba (si no lo está, no hace "
            "nada y te avisa). Úsala cuando, en una corrida de prueba, el "
            "usuario confirme por AskUserQuestion que quiere ver cómo "
            "habría quedado el resumen de notas de esta conversación — "
            "nunca la llames sin haber preguntado antes, y nunca más de "
            "una vez por conversación. `resumen` es el mismo tipo de "
            "contenido que normalmente iría en la sub-página real del "
            "paso 7 (ver esa sección de la skill): curado y breve, no el "
            "transcript. Devuelve la URL de la página creada — pásasela "
            "al usuario tal cual, en su mensaje, para que sepa dónde "
            "borrarla después; esta página NO es una Semana real ni "
            "cuelga de ninguna, así que borrarla no afecta ningún dato "
            "real."
        ),
        {"resumen": str},
    )
    async def guardar_notas_de_prueba(args: dict) -> dict:
        if not session.test_mode:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Esta herramienta solo funciona en modo prueba — "
                            "esta conversación no lo está, así que no hice "
                            "nada."
                        ),
                    }
                ]
            }
        resumen = str(args.get("resumen") or "").strip()
        try:
            url = await create_test_notes_page(resumen)
        except Exception as exc:  # noqa: BLE001
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            f"No se pudo guardar la página de notas de "
                            f"prueba ({exc}). Seguí sin guardar nada — "
                            f"avísale al usuario en una frase, sin sonar "
                            f"como si fuera un error grave."
                        ),
                    }
                ]
            }
        return {
            "content": [
                {
                    "type": "text",
                    "text": f"Página de notas de prueba creada: {url}",
                }
            ]
        }

    @tool(
        "mostrar_reporte",
        (
            "Muestra al usuario, en pantalla, una tarjeta con el menú, la "
            "lista de compras o el reporte final COMPLETO y actualizado. "
            "El usuario NO ve tu razonamiento ni los resultados de tus "
            "herramientas, solo tus mensajes de texto, esta tarjeta y tus "
            "preguntas: úsala siempre ANTES de una AskUserQuestion que le "
            "pida revisar o confirmar algo (la primera propuesta detallada, "
            "cada versión ajustada tras un cambio suyo, y el reporte final "
            "previo a guardar). Nunca digas 'te lo reenvío' o 'te lo "
            "muestro' sin llamar a esta herramienta o escribir el "
            "contenido en tu mensaje. `titulo` es corto (ej. 'Propuesta "
            "ajustada'); `contenido` va en markdown simple (títulos con "
            "**negrita**, listas con '- '). Si el reporte incluye lista de "
            "compras, NO la escribas en `contenido`: mándala en `compras` "
            "(una línea por insumo, con `lista` = proveedor o directa y "
            "`se_usa_en`), y la tarjeta la muestra con la cantidad editable "
            "por el usuario. Frutas de consumo familiar incluidas, cada una "
            "como su línea; si no hay cantidad, `cantidad` va vacía."
        ),
        {
            "type": "object",
            "properties": {
                "titulo": {"type": "string"},
                "contenido": {"type": "string"},
                "compras": {
                    "type": "array",
                    "description": (
                        "Líneas de la lista de compras, una por insumo, para "
                        "que el usuario edite cada cantidad en la tarjeta."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "insumo": {"type": "string"},
                            "cantidad": {"type": "string"},
                            "lista": {"type": "string", "enum": ["proveedor", "directa"]},
                            "se_usa_en": {"type": "string"},
                        },
                        "required": ["insumo", "cantidad", "lista"],
                    },
                },
            },
            "required": ["titulo", "contenido"],
        },
    )
    async def mostrar_reporte(args: dict) -> dict:
        if reporte_sin_compras_editables(args):
            return {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "NO se mostró: el reporte menciona la lista de "
                            "compras pero no enviaste `compras`. Vuelve a "
                            "llamar mostrar_reporte con el menú en `contenido` "
                            "(sin repetir las listas de compras ahí) y cada "
                            "insumo como línea de `compras` {insumo, cantidad, "
                            "lista: proveedor|directa, se_usa_en}."
                        ),
                    }
                ],
                "is_error": True,
            }
        # La tarjeta la manda al navegador drain_messages (agent_service.py)
        # leyendo esta misma llamada, para respetar el orden real de los
        # bloques; acá solo confirmamos.
        return {
            "content": [
                {
                    "type": "text",
                    "text": (
                        "Listo, el reporte ya se muestra en la pantalla del "
                        "usuario. Ahora sí puedes hacerle tu pregunta."
                    ),
                }
            ]
        }

    def _texto(msg: str) -> dict:
        return {"content": [{"type": "text", "text": msg}]}

    @tool(
        "registrar_consumo_familiar",
        (
            "Guarda en Semana_Insumo_Familiar los insumos de consumo "
            "familiar (frutas) que SÍ se van a pedir esta semana, en una "
            "sola llamada. Es parte OBLIGATORIA del paso 7: llámala justo "
            "después de crear la entrada de Semanas (con su id o URL en "
            "`semana_id`) y ANTES de cerrar_conversacion. `items` es una "
            "lista de {\"insumo\": nombre tal como está en Insumos, "
            "\"cantidad\": texto (ej. \"2\", \"2.5\"), \"unidad\": "
            "kg / unidad / caja / cajita / gramos / mano (opcional)}. "
            "Incluye solo lo que se pide esta semana, no lo que el usuario "
            "dijo que ya tiene en casa. No duplica filas si la llamas dos "
            "veces. En modo prueba no escribe nada."
        ),
        {"semana_id": str, "items": list},
    )
    async def registrar_consumo_familiar(args: dict) -> dict:
        if session.test_mode:
            return _texto(
                "Modo prueba: no se guardó el consumo familiar (es "
                "intencional). Sigue con el flujo normal."
            )
        crudo = str(args.get("semana_id") or "")
        hexid = re.sub(r"[^0-9a-fA-F]", "", crudo.split("?")[0].split("/")[-1])[-32:]
        if len(hexid) != 32:
            return _texto(
                "No pude leer el id de la Semana en `semana_id`; pásame el "
                "id o la URL que devolvió notion-create-pages."
            )
        semana_id = queries._canon_id(hexid)
        items = [i for i in (args.get("items") or []) if isinstance(i, dict) and i.get("insumo")]
        if not items:
            return _texto("`items` viene vacío: no hay nada que registrar.")

        conn = get_connection(settings.MENU_CACHE_DB_PATH)
        try:
            encontrados, faltantes = queries.resolver_insumos(conn, [str(i["insumo"]) for i in items])
        finally:
            conn.close()
        filas = [
            {
                "insumo_id": encontrados[str(i["insumo"])]["id"],
                "insumo_nombre": encontrados[str(i["insumo"])]["nombre"],
                "cantidad": str(i.get("cantidad") or ""),
                "unidad": str(i.get("unidad") or ""),
            }
            for i in items
            if str(i["insumo"]) in encontrados
        ]
        try:
            resultado = await create_family_consumption_rows(semana_id, filas) if filas else {"creadas": [], "ya_existian": []}
        except Exception as exc:  # noqa: BLE001
            return _texto(
                f"No se pudo guardar el consumo familiar ({exc}). Avísale al "
                "usuario en una frase que quedó pendiente."
            )
        partes = []
        if resultado["creadas"]:
            partes.append("Guardadas: " + ", ".join(resultado["creadas"]) + ".")
        if resultado["ya_existian"]:
            partes.append("Ya existían (no se duplicaron): " + ", ".join(resultado["ya_existian"]) + ".")
        if faltantes:
            partes.append(
                "NO están en el catálogo de Insumos, no se guardaron: "
                + ", ".join(faltantes)
                + ". Pregúntale al usuario si es otro nombre de un insumo existente."
            )
        return _texto(" ".join(partes) or "No se guardó nada.")

    return create_sdk_mcp_server(
        name="conversation",
        version="0.1.0",
        tools=[
            cerrar_conversacion,
            guardar_notas_de_prueba,
            mostrar_reporte,
            registrar_consumo_familiar,
        ],
    )
