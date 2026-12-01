import base64
import io
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime
from functools import wraps
from xml.sax.saxutils import escape

import anthropic
from flask import (
    Flask,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from google import genai
from google.genai import types
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    Image as RLImage,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from werkzeug.security import check_password_hash, generate_password_hash

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "cambia-esta-clave-secreta-facturas-2026")
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB máx. por subida

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

DB_PATH = os.path.join(DATA_DIR, "facturas.db")
UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

ADMIN_USER = os.environ.get("ADMIN_USER", "patricia").strip().lower()
ADMIN_PASS = os.environ.get("ADMIN_PASS", "admin123").strip()
ADMIN_NAME = os.environ.get("ADMIN_NAME", "Patricia").strip()

CLAUDE_CANDIDATES = [
    "claude-sonnet-5-5",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
]


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                nombre TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                es_admin INTEGER DEFAULT 0,
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS comprobantes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                usuario_id INTEGER NOT NULL DEFAULT 1,
                tipo TEXT NOT NULL CHECK(tipo IN ('compra', 'venta')),
                fecha TEXT NOT NULL,
                entidad TEXT NOT NULL,
                ruc TEXT DEFAULT '',
                nro_factura TEXT DEFAULT '',
                gravada_10 INTEGER DEFAULT 0,
                gravada_5 INTEGER DEFAULT 0,
                exenta INTEGER DEFAULT 0,
                iva_10 INTEGER DEFAULT 0,
                iva_5 INTEGER DEFAULT 0,
                total INTEGER DEFAULT 0,
                observacion TEXT DEFAULT '',
                imagen TEXT DEFAULT '',
                creado_en TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Migración automática si la tabla comprobantes ya existía sin usuario_id
        try:
            conn.execute("ALTER TABLE comprobantes ADD COLUMN usuario_id INTEGER NOT NULL DEFAULT 1")
        except sqlite3.OperationalError:
            pass

        # Crear usuario administrador inicial si no hay usuarios
        existe = conn.execute("SELECT COUNT(*) as c FROM usuarios").fetchone()["c"]
        if existe == 0:
            conn.execute(
                "INSERT INTO usuarios (username, nombre, password_hash, es_admin) VALUES (?, ?, ?, 1)",
                (ADMIN_USER, ADMIN_NAME, generate_password_hash(ADMIN_PASS)),
            )
        conn.commit()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Sesión expirada. Iniciá sesión nuevamente."}), 401
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session or not session.get("es_admin"):
            return jsonify({"error": "Acceso solo para administrador"}), 403
        return f(*args, **kwargs)
    return decorated


def format_gs(valor):
    return f"Gs. {int(round(valor)):,}".replace(",", ".")


def parse_int(val):
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        return int(round(val))
    limpio = str(val).replace(".", "").replace(",", "").strip()
    return int(limpio) if limpio.isdigit() else 0


def extraer_json_limpio(texto):
    texto = texto.strip()
    bloque = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", texto, re.DOTALL)
    if bloque:
        texto = bloque.group(1)
    else:
        inicio = texto.find("{")
        fin = texto.rfind("}")
        if inicio != -1 and fin != -1:
            texto = texto[inicio : fin + 1]
    return json.loads(texto)


def preparar_para_ia(raw_bytes, filename, mimetype):
    ext = os.path.splitext(filename or "")[1].lower()
    if ext == ".pdf" or mimetype == "application/pdf":
        return raw_bytes, "application/pdf"

    img = Image.open(io.BytesIO(raw_bytes))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "P", "LA"):
        fondo = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        fondo.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
        img = fondo
    else:
        img = img.convert("RGB")

    img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85, optimize=True)
    return out.getvalue(), "image/jpeg"


def leer_con_claude(raw_bytes, mime_type, prompt):
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    b64_data = base64.standard_b64encode(raw_bytes).decode("utf-8")

    if mime_type == "application/pdf":
        media_block = {
            "type": "document",
            "source": {
                "type": "base64",
                "media_type": "application/pdf",
                "data": b64_data,
            },
        }
    else:
        media_block = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": mime_type,
                "data": b64_data,
            },
        }

    errores = []
    for modelo in CLAUDE_CANDIDATES:
        print(f"[CLAUDE] Probando modelo: {modelo}", flush=True)
        try:
            msg = client.messages.create(
                model=modelo,
                max_tokens=1024,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            media_block,
                            {"type": "text", "text": prompt},
                        ],
                    }
                ],
            )
            print(f"[CLAUDE] OK - Respondió: {modelo}", flush=True)
            return extraer_json_limpio(msg.content[0].text), modelo
        except anthropic.NotFoundError as e:
            print(f"[CLAUDE] 404 (not_found_error) en {modelo}: {e}", flush=True)
            errores.append(f"{modelo}: 404 not_found_error")
        except Exception as e:
            print(f"[CLAUDE] Error en {modelo}: {e}", flush=True)
            errores.append(f"{modelo}: {e}")

    raise RuntimeError(" | ".join(errores))


def leer_con_gemini(raw_bytes, mime_type, prompt):
    client = genai.Client(api_key=GEMINI_API_KEY)
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Part.from_bytes(data=raw_bytes, mime_type=mime_type),
            prompt,
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    return extraer_json_limpio(response.text)


def guardar_archivo(file_storage):
    if not file_storage or not file_storage.filename:
        return ""

    ext = os.path.splitext(file_storage.filename)[1].lower()
    base_name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"

    if ext == ".pdf" or file_storage.mimetype == "application/pdf":
        filename = f"{base_name}.pdf"
        filepath = os.path.join(UPLOAD_FOLDER, filename)
        file_storage.save(filepath)
        return filename

    filename = f"{base_name}.jpg"
    filepath = os.path.join(UPLOAD_FOLDER, filename)

    img = Image.open(file_storage.stream)
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "P", "LA"):
        fondo = Image.new("RGB", img.size, (255, 255, 255))
        if img.mode == "P":
            img = img.convert("RGBA")
        fondo.paste(img, mask=img.split()[-1] if "A" in img.mode else None)
        img = fondo
    else:
        img = img.convert("RGB")

    img.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
    img.save(filepath, "JPEG", quality=82, optimize=True)
    return filename


def obtener_resumen_y_lista(usuario_id, mes=None, tipo="todos"):
    query = "SELECT * FROM comprobantes WHERE usuario_id = ?"
    params = [usuario_id]

    if mes:
        query += " AND substr(fecha, 1, 7) = ?"
        params.append(mes)
    if tipo in ("compra", "venta"):
        query += " AND tipo = ?"
        params.append(tipo)

    query += " ORDER BY fecha DESC, id DESC"

    with get_db() as conn:
        rows = [dict(r) for r in conn.execute(query, params).fetchall()]

        kpi_query = "SELECT * FROM comprobantes WHERE usuario_id = ?"
        kpi_params = [usuario_id]
        if mes:
            kpi_query += " AND substr(fecha, 1, 7) = ?"
            kpi_params.append(mes)
        all_rows = [dict(r) for r in conn.execute(kpi_query, kpi_params).fetchall()]

    compras = [r for r in all_rows if r["tipo"] == "compra"]
    ventas = [r for r in all_rows if r["tipo"] == "venta"]

    total_compras = sum(r["total"] for r in compras)
    total_ventas = sum(r["total"] for r in ventas)
    iva_compras_10 = sum(r["iva_10"] for r in compras)
    iva_compras_5 = sum(r["iva_5"] for r in compras)
    credito_fiscal = iva_compras_10 + iva_compras_5

    iva_ventas_10 = sum(r["iva_10"] for r in ventas)
    iva_ventas_5 = sum(r["iva_5"] for r in ventas)
    debito_fiscal = iva_ventas_10 + iva_ventas_5

    resumen = {
        "total_compras": total_compras,
        "total_ventas": total_ventas,
        "balance_neto": total_ventas - total_compras,
        "cant_compras": len(compras),
        "cant_ventas": len(ventas),
        "iva_compras_10": iva_compras_10,
        "iva_compras_5": iva_compras_5,
        "credito_fiscal": credito_fiscal,
        "iva_ventas_10": iva_ventas_10,
        "iva_ventas_5": iva_ventas_5,
        "debito_fiscal": debito_fiscal,
        "saldo_iva": debito_fiscal - credito_fiscal,
    }
    return rows, resumen


# --- AUTENTICACIÓN ---

@app.route("/login", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("index"))

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")

        with get_db() as conn:
            user = conn.execute("SELECT * FROM usuarios WHERE username = ?", (username,)).fetchone()

        if user and check_password_hash(user["password_hash"], password):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["nombre"] = user["nombre"]
            session["es_admin"] = bool(user["es_admin"])
            return redirect(url_for("index"))
        error = "Usuario o contraseña incorrectos"

    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# --- GESTIÓN DE USUARIOS (SOLO ADMIN) ---

@app.route("/api/usuarios", methods=["GET"])
@admin_required
def listar_usuarios():
    with get_db() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, username, nombre, es_admin, creado_en FROM usuarios ORDER BY id ASC"
            ).fetchall()
        ]
    return jsonify({"usuarios": rows})


@app.route("/api/usuarios", methods=["POST"])
@admin_required
def crear_usuario():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip().lower()
    nombre = str(data.get("nombre") or "").strip()
    password = str(data.get("password") or "").strip()
    es_admin = 1 if data.get("es_admin") else 0

    if not username or not nombre or len(password) < 4:
        return jsonify({"error": "Completá nombre, usuario y una contraseña de al menos 4 caracteres"}), 400

    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO usuarios (username, nombre, password_hash, es_admin) VALUES (?, ?, ?, ?)",
                (username, nombre, generate_password_hash(password), es_admin),
            )
            conn.commit()
    except sqlite3.IntegrityError:
        return jsonify({"error": "Ese nombre de usuario ya existe"}), 400

    return jsonify({"ok": True}), 201


@app.route("/api/usuarios/<int:uid>", methods=["DELETE"])
@admin_required
def eliminar_usuario(uid):
    if uid == session["user_id"]:
        return jsonify({"error": "No podés eliminar tu propio usuario"}), 400

    with get_db() as conn:
        files = conn.execute("SELECT imagen FROM comprobantes WHERE usuario_id = ?", (uid,)).fetchall()
        for f in files:
            if f["imagen"]:
                ruta = os.path.join(UPLOAD_FOLDER, f["imagen"])
                if os.path.exists(ruta):
                    os.remove(ruta)
        conn.execute("DELETE FROM comprobantes WHERE usuario_id = ?", (uid,))
        conn.execute("DELETE FROM usuarios WHERE id = ?", (uid,))
        conn.commit()
    return jsonify({"ok": True})


# --- APP PRINCIPAL ---

@app.route("/")
@login_required
def index():
    return render_template(
        "index.html",
        usuario_nombre=session.get("nombre", ""),
        es_admin=session.get("es_admin", False),
    )


@app.route("/uploads/<path:filename>")
@login_required
def uploaded_file(filename):
    with get_db() as conn:
        row = conn.execute(
            "SELECT id FROM comprobantes WHERE imagen = ? AND usuario_id = ?",
            (filename, session["user_id"]),
        ).fetchone()
    if not row:
        return "No autorizado", 403
    return send_from_directory(UPLOAD_FOLDER, filename)


@app.route("/api/leer-factura", methods=["POST"])
@login_required
def leer_factura():
    if not ANTHROPIC_API_KEY and not GEMINI_API_KEY:
        return jsonify({"error": "Falta configurar ANTHROPIC_API_KEY o GEMINI_API_KEY"}), 500

    if "archivo" not in request.files or not request.files["archivo"].filename:
        return jsonify({"error": "No se recibió ningún archivo"}), 400

    archivo = request.files["archivo"]
    tipo = request.form.get("tipo", "compra").strip().lower()

    try:
        raw_bytes, mime_type = preparar_para_ia(
            archivo.read(), archivo.filename, archivo.mimetype
        )
    except Exception as e:
        print(f"[IMG] Error al procesar ({archivo.filename}, {archivo.mimetype}): {e}", flush=True)
        return jsonify({"error": f"No se pudo procesar la imagen: {e}"}), 400

    rol_entidad = (
        "el EMISOR / PROVEEDOR (quien vende)"
        if tipo == "compra"
        else "el CLIENTE / RECEPTOR (a quien se facturó)"
    )

    prompt = f"""
    Sos un asistente contable experto en facturas de Paraguay (DNIT / SIFEN / facturas físicas y electrónicas).
    Analizá el comprobante adjunto y devolvé ÚNICAMENTE un objeto JSON válido (sin texto adicional) con estas claves exactas:
    {{
      "fecha": "YYYY-MM-DD (si no se ve, cadena vacía)",
      "entidad": "Nombre o Razón Social de {rol_entidad}",
      "ruc": "RUC de {rol_entidad} (ej: 80012345-6)",
      "nro_factura": "Número de factura (ej: 001-001-0001234)",
      "gravada_10": 0,
      "gravada_5": 0,
      "exenta": 0,
      "observacion": "Resumen corto del concepto o productos principales (máx. 60 caracteres)"
    }}
    Reglas:
    - Los montos gravada_10, gravada_5 y exenta deben ser números enteros en Guaraníes (sin puntos ni símbolos).
    - En Paraguay, gravada_10 es el subtotal de la columna 10% (IVA incluido), gravada_5 es el subtotal de la columna 5% (IVA incluido), y exenta es el subtotal de la columna Exentas.
    - Si la factura solo muestra un total general con IVA 10% sin discriminar, colocá ese total en gravada_10.
    - No inventes datos que no estén en el documento.
    """

    datos = None
    motor_usado = ""
    ultimo_error = ""

    if ANTHROPIC_API_KEY:
        try:
            datos, modelo_usado = leer_con_claude(raw_bytes, mime_type, prompt)
            motor_usado = f"Claude ({modelo_usado})"
        except Exception as e:
            ultimo_error = f"Claude: {e}"

    if datos is None and GEMINI_API_KEY:
        try:
            print("[GEMINI] Usando respaldo gemini-2.5-flash", flush=True)
            datos = leer_con_gemini(raw_bytes, mime_type, prompt)
            motor_usado = "Gemini (gemini-2.5-flash)"
        except Exception as e:
            print(f"[GEMINI] Error: {e}", flush=True)
            ultimo_error = f"{ultimo_error} | Gemini: {e}".strip(" |")

    if datos is None:
        return jsonify({"error": f"No se pudo leer el comprobante ({ultimo_error})"}), 500

    return jsonify(
        {
            "ok": True,
            "motor": motor_usado,
            "datos": {
                "fecha": str(datos.get("fecha") or "").strip(),
                "entidad": str(datos.get("entidad") or "").strip(),
                "ruc": str(datos.get("ruc") or "").strip(),
                "nro_factura": str(datos.get("nro_factura") or "").strip(),
                "gravada_10": parse_int(datos.get("gravada_10")),
                "gravada_5": parse_int(datos.get("gravada_5")),
                "exenta": parse_int(datos.get("exenta")),
                "observacion": str(datos.get("observacion") or "").strip(),
            },
        }
    )


@app.route("/api/comprobantes", methods=["GET"])
@login_required
def listar_comprobantes():
    mes = request.args.get("mes", "").strip()
    tipo = request.args.get("tipo", "todos").strip()
    rows, resumen = obtener_resumen_y_lista(session["user_id"], mes or None, tipo)
    return jsonify({"comprobantes": rows, "resumen": resumen})


@app.route("/api/comprobantes", methods=["POST"])
@login_required
def crear_comprobante():
    tipo = request.form.get("tipo", "compra").strip().lower()
    if tipo not in ("compra", "venta"):
        return jsonify({"error": "Tipo inválido"}), 400

    fecha = request.form.get("fecha", "").strip() or datetime.now().strftime("%Y-%m-%d")
    entidad = request.form.get("entidad", "").strip()
    if not entidad:
        return jsonify({"error": "Ingresá el proveedor o cliente"}), 400

    ruc = request.form.get("ruc", "").strip()
    nro_factura = request.form.get("nro_factura", "").strip()
    observacion = request.form.get("observacion", "").strip()

    g10 = parse_int(request.form.get("gravada_10"))
    g5 = parse_int(request.form.get("gravada_5"))
    exenta = parse_int(request.form.get("exenta"))

    total = g10 + g5 + exenta
    if total <= 0:
        return jsonify({"error": "El monto total debe ser mayor a 0"}), 400

    iva_10 = round(g10 / 11) if g10 > 0 else 0
    iva_5 = round(g5 / 21) if g5 > 0 else 0

    archivo_nombre = ""
    if "imagen" in request.files and request.files["imagen"].filename:
        try:
            archivo_nombre = guardar_archivo(request.files["imagen"])
        except Exception as e:
            return jsonify({"error": f"No se pudo procesar el archivo: {e}"}), 400

    with get_db() as conn:
        cur = conn.execute(
            """
            INSERT INTO comprobantes
            (usuario_id, tipo, fecha, entidad, ruc, nro_factura, gravada_10, gravada_5, exenta, iva_10, iva_5, total, observacion, imagen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session["user_id"],
                tipo,
                fecha,
                entidad,
                ruc,
                nro_factura,
                g10,
                g5,
                exenta,
                iva_10,
                iva_5,
                total,
                observacion,
                archivo_nombre,
            ),
        )
        conn.commit()
        nuevo_id = cur.lastrowid

    return jsonify({"ok": True, "id": nuevo_id}), 201


@app.route("/api/comprobantes/<int:comp_id>", methods=["DELETE"])
@login_required
def eliminar_comprobante(comp_id):
    with get_db() as conn:
        row = conn.execute(
            "SELECT imagen FROM comprobantes WHERE id = ? AND usuario_id = ?",
            (comp_id, session["user_id"]),
        ).fetchone()
        if not row:
            return jsonify({"error": "No encontrado"}), 404
        if row["imagen"]:
            ruta = os.path.join(UPLOAD_FOLDER, row["imagen"])
            if os.path.exists(ruta):
                os.remove(ruta)
        conn.execute(
            "DELETE FROM comprobantes WHERE id = ? AND usuario_id = ?",
            (comp_id, session["user_id"]),
        )
        conn.commit()
    return jsonify({"ok": True})


@app.route("/exportar-pdf")
@login_required
def exportar_pdf():
    mes = request.args.get("mes", "").strip()
    tipo = request.args.get("tipo", "todos").strip()
    rows, resumen = obtener_resumen_y_lista(session["user_id"], mes or None, tipo)
    rows_ordenados = sorted(rows, key=lambda x: (x["fecha"], x["id"]))

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=1.5 * cm,
        rightMargin=1.5 * cm,
        topMargin=1.5 * cm,
        bottomMargin=1.5 * cm,
    )

    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle(
        "Titulo",
        parent=styles["Heading1"],
        fontSize=16,
        textColor=colors.HexColor("#0f172a"),
        spaceAfter=4,
    )
    sub_style = ParagraphStyle(
        "Sub",
        parent=styles["Normal"],
        fontSize=9.5,
        textColor=colors.HexColor("#475569"),
        spaceAfter=12,
    )
    seccion_style = ParagraphStyle(
        "Seccion",
        parent=styles["Heading2"],
        fontSize=12,
        textColor=colors.HexColor("#1e293b"),
        spaceBefore=12,
        spaceAfter=6,
    )
    celda_style = ParagraphStyle(
        "Celda",
        parent=styles["Normal"],
        fontSize=8,
        leading=10,
    )

    elementos = []
    periodo_txt = mes if mes else "Histórico completo"
    filtro_txt = {"todos": "Compras y Ventas", "compra": "Solo Compras", "venta": "Solo Ventas"}.get(tipo, "Todos")
    perfil_txt = session.get("nombre", "")

    elementos.append(Paragraph(f"Reporte de Comprobantes e IVA — {escape(perfil_txt)}", titulo_style))
    elementos.append(
        Paragraph(
            f"Período: <b>{escape(periodo_txt)}</b> &nbsp;|&nbsp; Filtro: <b>{escape(filtro_txt)}</b> &nbsp;|&nbsp; Generado: {datetime.now().strftime('%d/%m/%Y %H:%M')}",
            sub_style,
        )
    )

    saldo_label = "IVA a Pagar" if resumen["saldo_iva"] >= 0 else "Saldo IVA a Favor"
    resumen_data = [
        ["Concepto", "Monto", "Detalle IVA", "Monto IVA"],
        ["Total Ventas", format_gs(resumen["total_ventas"]), "Débito Fiscal (10% + 5%)", format_gs(resumen["debito_fiscal"])],
        ["Total Compras", format_gs(resumen["total_compras"]), "Crédito Fiscal (10% + 5%)", format_gs(resumen["credito_fiscal"])],
        ["Balance Neto (Ventas - Compras)", format_gs(resumen["balance_neto"]), saldo_label, format_gs(abs(resumen["saldo_iva"]))],
    ]
    t_resumen = Table(resumen_data, colWidths=[5.2 * cm, 3.8 * cm, 5.2 * cm, 3.8 * cm])
    t_resumen.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f172a")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8.5),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
                ("BACKGROUND", (0, 3), (-1, 3), colors.HexColor("#f1f5f9")),
                ("FONTNAME", (0, 3), (-1, 3), "Helvetica-Bold"),
                ("ALIGN", (1, 1), (1, -1), "RIGHT"),
                ("ALIGN", (3, 1), (3, -1), "RIGHT"),
                ("PADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    elementos.append(t_resumen)
    elementos.append(Spacer(1, 10))

    elementos.append(Paragraph(f"Detalle de Comprobantes ({len(rows_ordenados)})", seccion_style))
    if rows_ordenados:
        tabla_data = [["Fecha", "Tipo", "Proveedor / Cliente", "N.º Factura", "IVA 10%", "IVA 5%", "Total"]]
        for r in rows_ordenados:
            tabla_data.append(
                [
                    r["fecha"],
                    "COMPRA" if r["tipo"] == "compra" else "VENTA",
                    Paragraph(
                        f"{escape(r['entidad'])}<br/><font size=7 color='#64748b'>{escape(r['ruc'] or '')}</font>",
                        celda_style,
                    ),
                    r["nro_factura"] or "-",
                    format_gs(r["iva_10"]),
                    format_gs(r["iva_5"]),
                    format_gs(r["total"]),
                ]
            )

        t_det = Table(
            tabla_data,
            colWidths=[2.0 * cm, 1.7 * cm, 5.3 * cm, 2.7 * cm, 2.0 * cm, 1.9 * cm, 2.4 * cm],
            repeatRows=1,
        )
        t_det.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e293b")),
                    ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTSIZE", (0, 0), (-1, -1), 7.8),
                    ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("ALIGN", (4, 1), (6, -1), "RIGHT"),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
                    ("PADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        elementos.append(t_det)
    else:
        elementos.append(Paragraph("No hay comprobantes registrados para este período.", sub_style))

    doc.build(elementos)
    buffer.seek(0)

    writer = PdfWriter()
    for page in PdfReader(buffer).pages:
        writer.add_page(page)

    con_archivo = [
        r for r in rows_ordenados
        if r["imagen"] and os.path.exists(os.path.join(UPLOAD_FOLDER, r["imagen"]))
    ]

    for idx, r in enumerate(con_archivo, start=1):
        ruta_archivo = os.path.join(UPLOAD_FOLDER, r["imagen"])

        if r["imagen"].lower().endswith(".pdf"):
            try:
                adj_reader = PdfReader(ruta_archivo)
                for page in adj_reader.pages:
                    writer.add_page(page)
            except Exception:
                continue
        else:
            img_buf = io.BytesIO()
            img_doc = SimpleDocTemplate(
                img_buf,
                pagesize=A4,
                leftMargin=1.5 * cm,
                rightMargin=1.5 * cm,
                topMargin=1.5 * cm,
                bottomMargin=1.5 * cm,
            )
            tipo_lbl = "COMPRA" if r["tipo"] == "compra" else "VENTA"
            img_elems = [
                Paragraph(
                    f"Comprobante #{idx} — {tipo_lbl} | {r['fecha']} | {escape(r['entidad'])}",
                    seccion_style,
                ),
                Paragraph(
                    f"RUC: {escape(r['ruc'] or '-')} &nbsp;|&nbsp; N.º: {escape(r['nro_factura'] or '-')} &nbsp;|&nbsp; "
                    f"Total: <b>{format_gs(r['total'])}</b> (IVA 10%: {format_gs(r['iva_10'])} | IVA 5%: {format_gs(r['iva_5'])})",
                    sub_style,
                ),
            ]
            with Image.open(ruta_archivo) as im:
                w, h = im.size
            max_w, max_h = 17.5 * cm, 22.0 * cm
            ratio = min(max_w / w, max_h / h)
            img_elems.append(RLImage(ruta_archivo, width=w * ratio, height=h * ratio))

            img_doc.build(img_elems)
            img_buf.seek(0)
            for page in PdfReader(img_buf).pages:
                writer.add_page(page)

    final_buffer = io.BytesIO()
    writer.write(final_buffer)
    final_buffer.seek(0)

    nombre_pdf = f"Facturas_{session.get('username', 'perfil')}_{mes or 'historico'}_{tipo}.pdf"
    return send_file(final_buffer, as_attachment=True, download_name=nombre_pdf, mimetype="application/pdf")


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
