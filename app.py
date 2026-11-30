import io
import os
import sqlite3
import uuid
from datetime import datetime
from xml.sax.saxutils import escape

from flask import Flask, jsonify, render_template, request, send_file, send_from_directory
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

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024  # 25 MB máx. por subida

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

DB_PATH = os.path.join(DATA_DIR, "facturas.db")
UPLOAD_FOLDER = os.path.join(DATA_DIR, "uploads")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS comprobantes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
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
        conn.commit()


def format_gs(valor):
    return f"Gs. {int(round(valor)):,}".replace(",", ".")


def parse_int(val):
    if not val:
        return 0
    limpio = str(val).replace(".", "").replace(",", "").strip()
    return int(limpio) if limpio.isdigit() else 0


def guardar_archivo(file_storage):
    if not file_storage or not file_storage.filename:
        return ""

    ext = os.path.splitext(file_storage.filename)[1].lower()
    base_name = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}"

    # Si es PDF, se guarda directamente
    if ext == ".pdf" or file_storage.mimetype == "application/pdf":
        filename = f"{base_name}.pdf"
        filepath = os.path.join(UPLOAD_FOLDER, filename)
        file_storage.save(filepath)
        return filename

    # Si es imagen, se corrige orientación, redimensiona y guarda como JPG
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


def obtener_resumen_y_lista(mes=None, tipo="todos"):
    query = "SELECT * FROM comprobantes WHERE 1=1"
    params = []

    if mes:
        query += " AND substr(fecha, 1, 7) = ?"
        params.append(mes)
    if tipo in ("compra", "venta"):
        query += " AND tipo = ?"
        params.append(tipo)

    query += " ORDER BY fecha DESC, id DESC"

    with get_db() as conn:
        rows = [dict(r) for r in conn.execute(query, params).fetchall()]

        kpi_query = "SELECT * FROM comprobantes WHERE 1=1"
        kpi_params = []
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


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


@app.route("/api/comprobantes", methods=["GET"])
def listar_comprobantes():
    mes = request.args.get("mes", "").strip()
    tipo = request.args.get("tipo", "todos").strip()
    rows, resumen = obtener_resumen_y_lista(mes or None, tipo)
    return jsonify({"comprobantes": rows, "resumen": resumen})


@app.route("/api/comprobantes", methods=["POST"])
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

    # Cálculo estándar de IVA incluido en Paraguay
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
            (tipo, fecha, entidad, ruc, nro_factura, gravada_10, gravada_5, exenta, iva_10, iva_5, total, observacion, imagen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tipo, fecha, entidad, ruc, nro_factura, g10, g5, exenta, iva_10, iva_5, total, observacion, archivo_nombre),
        )
        conn.commit()
        nuevo_id = cur.lastrowid

    return jsonify({"ok": True, "id": nuevo_id}), 201


@app.route("/api/comprobantes/<int:comp_id>", methods=["DELETE"])
def eliminar_comprobante(comp_id):
    with get_db() as conn:
        row = conn.execute("SELECT imagen FROM comprobantes WHERE id = ?", (comp_id,)).fetchone()
        if not row:
            return jsonify({"error": "No encontrado"}), 404
        if row["imagen"]:
            ruta = os.path.join(UPLOAD_FOLDER, row["imagen"])
            if os.path.exists(ruta):
                os.remove(ruta)
        conn.execute("DELETE FROM comprobantes WHERE id = ?", (comp_id,))
        conn.commit()
    return jsonify({"ok": True})


@app.route("/exportar-pdf")
def exportar_pdf():
    mes = request.args.get("mes", "").strip()
    tipo = request.args.get("tipo", "todos").strip()
    rows, resumen = obtener_resumen_y_lista(mes or None, tipo)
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

    elementos.append(Paragraph("Reporte de Comprobantes e IVA", titulo_style))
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

    # 1. Construir PDF base (carátula + resumen + tabla)
    doc.build(elementos)
    buffer.seek(0)

    writer = PdfWriter()
    for page in PdfReader(buffer).pages:
        writer.add_page(page)

    # 2. Adjuntar imágenes y PDFs en orden cronológico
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

    nombre_pdf = f"Facturas_{mes or 'historico'}_{tipo}.pdf"
    return send_file(final_buffer, as_attachment=True, download_name=nombre_pdf, mimetype="application/pdf")


init_db()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
