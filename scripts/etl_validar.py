import argparse
import json
from pathlib import Path
import pandas as pd

REQUIRED_SHEETS = [
    "jornadas",
    "compras",
    "recetas",
    "ingredientes",
    "receta_ingredientes",
    "parametros",
]

def main():
    parser = argparse.ArgumentParser(description="Validador y ETL para Comedor Popular Virgen de Loreta")
    parser.add_argument("--input", default="data/raw/Plantilla_digitalizacion_comedor_v4.xlsx")
    parser.add_argument("--outdir", default="data/processed")
    parser.add_argument("--strict", action="store_true", help="Bloquea exportación si hay ERRORES")
    args = parser.parse_args()

    xlsx_path = Path(args.input)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    if not xlsx_path.exists():
        raise FileNotFoundError(f"No se encontró el archivo: {xlsx_path}")

    xls = pd.ExcelFile(xlsx_path)
    missing_sheets = [s for s in REQUIRED_SHEETS if s not in xls.sheet_names]
    if missing_sheets:
        raise ValueError(f"Faltan hojas requeridas: {missing_sheets}")

    jornadas = pd.read_excel(xlsx_path, sheet_name="jornadas")
    compras = pd.read_excel(xlsx_path, sheet_name="compras")
    recetas = pd.read_excel(xlsx_path, sheet_name="recetas")
    ingredientes = pd.read_excel(xlsx_path, sheet_name="ingredientes")
    rec_ing = pd.read_excel(xlsx_path, sheet_name="receta_ingredientes")
    parametros = pd.read_excel(xlsx_path, sheet_name="parametros")

    errores = []
    warnings = []

    # 1. Parámetros base
    params_dict = dict(zip(parametros["parametro"].astype(str).str.strip(), parametros["valor"]))

    # 2. Validación de jornadas HIST (meta: 60 válidas)
    j = jornadas.copy()
    j["fase"] = j["fase"].astype(str).str.strip()
    j["estado"] = j["estado"].astype(str).str.strip().str.upper()

    hist_validas = j[(j["fase"] == "HIST") & (j["estado"] != "EXCLUIDA")].copy()
    if len(hist_validas) != 60:
        errores.append(f"HIST válidas = {len(hist_validas)} (se esperan exactamente 60).")

    # Fechas duplicadas en HIST válidas
    if hist_validas["fecha"].duplicated().any():
        dups = hist_validas[hist_validas["fecha"].duplicated()]["id_jornada"].tolist()
        errores.append(f"Fechas duplicadas en HIST válidas: {dups}")

    # Nulos críticos en HIST válidas
    cols_criticas = ["raciones_est", "raciones_ate", "sopa_id", "segundo_id", "costo_est", "costo_real", "gasto_midis"]
    for col in cols_criticas:
        if col in hist_validas.columns:
            n_null = int(hist_validas[col].isna().sum())
            if n_null > 0:
                errores.append(f"HIST válidas tiene {n_null} nulos en '{col}'.")

    # Privacidad: códigos S01..S20 (sin nombres reales)
    for col_soc in ["socia_1", "socia_2"]:
        if col_soc in j.columns:
            vals = j[col_soc].dropna().astype(str).str.strip()
            invalidos = vals[~vals.str.match(r"^S\d{2}$")].unique().tolist()
            if invalidos:
                errores.append(f"Posibles nombres o códigos inválidos en '{col_soc}': {invalidos[:10]}")

    # 3. Integridad referencial
    rec_ids = set(recetas["receta_id"].dropna().astype(str).str.strip())
    ing_ids = set(ingredientes["ingrediente_id"].dropna().astype(str).str.strip())

    for col_rec in ["sopa_id", "segundo_id"]:
        if col_rec in hist_validas.columns:
            used = set(hist_validas[col_rec].dropna().astype(str).str.strip())
            huerfanas = sorted(used - rec_ids)
            if huerfanas:
                errores.append(f"IDs en jornadas.{col_rec} no existen en 'recetas': {huerfanas}")

    compras_validas = compras.dropna(subset=["id_jornada", "ingrediente_id"]).copy()
    compras_ing_used = set(compras_validas["ingrediente_id"].astype(str).str.strip())
    huerfanos_comp = sorted(compras_ing_used - ing_ids)
    if huerfanos_comp:
        errores.append(f"IDs en compras.ingrediente_id no existen en 'ingredientes': {huerfanos_comp}")

    # 4. Cuadre de compras vs. costo_real
    if "dif_compras" in hist_validas.columns:
        dif_nonzero = hist_validas[hist_validas["dif_compras"].fillna(0).abs() > 0.01]
        if len(dif_nonzero) > 0:
            warnings.append(
                f"{len(dif_nonzero)} jornadas HIST tienen dif_compras != 0: "
                f"{dif_nonzero['id_jornada'].tolist()[:10]}"
            )

    # 5. Precios unitarios derivados de compras (mediana y último)
    compras_validas["cantidad"] = pd.to_numeric(compras_validas["cantidad"], errors="coerce")
    compras_validas["monto"] = pd.to_numeric(compras_validas["monto"], errors="coerce")
    compras_p = compras_validas[(compras_validas["cantidad"] > 0) & (compras_validas["monto"] > 0)].copy()
    compras_p["precio_calc"] = compras_p["monto"] / compras_p["cantidad"]

    precios_ref = {}
    for ing_id, grp in compras_p.groupby("ingrediente_id"):
        ing_id = str(ing_id).strip()
        precios_ref[ing_id] = {
            "mediana": round(float(grp["precio_calc"].median()), 4),
            "ultimo": round(float(grp["precio_calc"].iloc[-1]), 4),
            "n_obs": int(len(grp)),
        }

    # Ingredientes sin precio observado
    sin_precio = sorted(ing_ids - set(precios_ref.keys()))
    if sin_precio:
        warnings.append(f"{len(sin_precio)} ingredientes no tienen precio calculado en 'compras'.")


    # --- SECCIÓN TEMPORAL: auditoría de ingredientes sin precio ---
    ing_meta = (
        ingredientes.assign(
            ingrediente_id=ingredientes["ingrediente_id"].astype(str).str.strip()
        )
        .set_index("ingrediente_id")
    )

    faltantes_detalle = []
    for ing_id in sin_precio:
        row = ing_meta.loc[ing_id] if ing_id in ing_meta.index else {}
        faltantes_detalle.append({
            "ingrediente_id": ing_id,
            "nombre": row.get("nombre") if hasattr(row, "get") else row["nombre"],
            "rubro": row.get("rubro") if hasattr(row, "get") else row["rubro"],
            "unidad_base": row.get("unidad_base") if hasattr(row, "get") else row["unidad_base"],
        })

    if faltantes_detalle:
        print("\n[AUDIT TEMP] Ingredientes sin precio calculado en 'compras':")
        for item in faltantes_detalle:
            print(
                f"  - {item['ingrediente_id']} | {item['nombre']} "
                f"| rubro={item['rubro']} | unidad={item['unidad_base']}"
            )

    # Opcional: guardar CSV temporal para revisar con calma
    pd.DataFrame(faltantes_detalle).to_csv(
        outdir / "tmp_ingredientes_sin_precio.csv", index=False, encoding="utf-8"
    )
    # --- FIN SECCIÓN TEMPORAL ---



    # Reporte
    reporte = {
        "archivo": str(xlsx_path),
        "n_hist_validas": int(len(hist_validas)),
        "errores_count": len(errores),
        "warnings_count": len(warnings),
        "errores": errores,
        "warnings": warnings,
    }
    (outdir / "reporte_validacion.json").write_text(
        json.dumps(reporte, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"Validación terminada | Errores: {len(errores)} | Warnings: {len(warnings)}")
    for e in errores:
        print("  [ERROR]", e)
    for w in warnings:
        print("  [WARN] ", w)

    if args.strict and errores:
        print("Modo --strict activo: exportación cancelada.")
        return

    # 6. Exportar historico.csv ordenado cronológicamente (48 train / 12 val)
    hist_export = hist_validas.sort_values("fecha").reset_index(drop=True)
    hist_export["subconjunto_etl"] = ["TRAIN" if i < 48 else "VAL" for i in range(len(hist_export))]
    cols_export = [
        c for c in [
            "id_jornada", "fecha", "dia_semana", "semana_iso",
            "sopa_id", "segundo_id", "raciones_est", "raciones_ate",
            "costo_est", "costo_real", "gasto_midis", "subconjunto_etl",
        ] if c in hist_export.columns
    ]
    hist_export[cols_export].to_csv(outdir / "historico.csv", index=False, encoding="utf-8")

    # 7. Exportar catalogo.json
    catalogo = {
        "parametros": params_dict,
        "recetas": recetas.where(pd.notna(recetas), None).to_dict(orient="records"),
        "ingredientes": ingredientes.where(pd.notna(ingredientes), None).to_dict(orient="records"),
        "receta_ingredientes": rec_ing.dropna(subset=["receta_id", "ingrediente_id"]).where(pd.notna(rec_ing), None).to_dict(orient="records"),
        "precios_ref": precios_ref,
    }
    (outdir / "catalogo.json").write_text(
        json.dumps(catalogo, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    print(f"Exportados: {outdir / 'historico.csv'}, {outdir / 'catalogo.json'}, {outdir / 'reporte_validacion.json'}")

if __name__ == "__main__":
    main()