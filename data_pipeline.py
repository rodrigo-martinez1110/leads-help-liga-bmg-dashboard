from __future__ import annotations

import io
import math
import re
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping

import pandas as pd


ALL_ORIGINS = "Todas"
UNKNOWN_ORIGIN = "Origem não identificada"
LEAD_COLUMNS = {"Lead.cpf", "Lead.criadoEm", "Lead.numeroWhatsappOrigem"}
PRODUCTION_REQUIRED_COLUMNS = {"do_cpf_cliente", "ic_producao"}
PRODUCTION_DATE_COLUMNS = ("dt_contrato", "dt_referencia")
SENSITIVE_COLUMNS = {
    "cpf_normalizado",
    "do_cpf_cliente",
    "Lead.cpf",
    "nu_contrato",
    "nome",
    "Lead.nome",
    "Lead.telefone",
}


class SourceFormatError(ValueError):
    pass


def _is_production_frame(columns: set[str]) -> bool:
    return PRODUCTION_REQUIRED_COLUMNS.issubset(columns) and any(
        date_column in columns for date_column in PRODUCTION_DATE_COLUMNS
    )


@dataclass(frozen=True)
class DashboardView:
    kpis: dict[str, Any]
    daily: pd.DataFrame
    reasons: pd.DataFrame
    production_by_product: pd.DataFrame
    production_by_region: pd.DataFrame
    production_scope: pd.DataFrame
    origin_summary: pd.DataFrame
    store_options: pd.DataFrame = field(
        default_factory=lambda: pd.DataFrame(columns=["franqueado", "loja_codigo", "loja"])
    )


@dataclass(frozen=True)
class DashboardData:
    views: dict[str, DashboardView]
    data_quality: dict[str, int]
    period_start: str | None
    period_end: str | None


def _clean_number(value: Any) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    text = str(value).strip()
    if not text or text.lower() in {"nan", "nat", "none"}:
        return ""
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    if "e" in text.lower():
        try:
            text = format(Decimal(text), "f")
        except InvalidOperation:
            pass
    return re.sub(r"\D", "", text)


def _normalize_cpf(value: Any) -> str | None:
    digits = _clean_number(value)
    if len(digits) == 10:
        digits = digits.zfill(11)
    if len(digits) != 11 or len(set(digits)) == 1:
        return None

    first_check = sum(int(digits[index]) * (10 - index) for index in range(9))
    first_digit = (first_check * 10 % 11) % 10
    if first_digit != int(digits[9]):
        return None

    second_check = sum(int(digits[index]) * (11 - index) for index in range(10))
    second_digit = (second_check * 10 % 11) % 10
    return digits if second_digit == int(digits[10]) else None


def _normalize_phone(value: Any) -> str:
    digits = _clean_number(value)
    if len(digits) in {10, 11}:
        digits = "55" + digits
    return digits


def parse_origin_mapping(text: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for line in text.splitlines():
        if ":" not in line or line.lstrip().startswith("#"):
            continue
        raw_number, label = line.split(":", 1)
        number = _normalize_phone(raw_number)
        label = label.strip()
        if number and label:
            mapping[number] = label
    return mapping


def _read_csv_bytes(raw: bytes, name: str) -> pd.DataFrame:
    errors: list[str] = []
    for encoding in ("utf-8", "latin1"):
        try:
            first_line = raw.decode(encoding).splitlines()[0]
            delimiters = [",", ";", "\t", "|"]
            separator = max(delimiters, key=first_line.count)
            return pd.read_csv(io.BytesIO(raw), dtype=str, encoding=encoding, sep=separator)
        except UnicodeDecodeError as error:
            errors.append(f"{encoding}: {error}")
    raise SourceFormatError(f"Não foi possível ler {name} como CSV: {'; '.join(errors)}")


def _read_path(path: Path) -> list[tuple[str, pd.DataFrame]]:
    suffix = path.suffix.lower()
    if suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            return _read_zip(archive)
    if suffix == ".csv":
        return [(path.name, _read_csv_bytes(path.read_bytes(), path.name))]
    if suffix in {".xlsx", ".xls"}:
        workbook = pd.ExcelFile(path)
        sheets = workbook.sheet_names
        sheet = "in" if "in" in sheets else sheets[0]
        return [(f"{path.name}:{sheet}", pd.read_excel(path, sheet_name=sheet, dtype=str))]
    raise SourceFormatError(f"Formato não suportado: {path.suffix}")


def _read_zip(archive: zipfile.ZipFile) -> list[tuple[str, pd.DataFrame]]:
    frames: list[tuple[str, pd.DataFrame]] = []
    for info in archive.infolist():
        if info.is_dir() or Path(info.filename).suffix.lower() != ".csv":
            continue
        frames.append((info.filename, _read_csv_bytes(archive.read(info), info.filename)))
    return frames


def _read_bytes(raw: bytes, name: str) -> list[tuple[str, pd.DataFrame]]:
    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if "xl/workbook.xml" in archive.namelist():
                workbook = pd.ExcelFile(io.BytesIO(raw))
                sheet = "in" if "in" in workbook.sheet_names else workbook.sheet_names[0]
                return [(f"{name}:{sheet}", pd.read_excel(io.BytesIO(raw), sheet_name=sheet, dtype=str))]
            return _read_zip(archive)
    if name.lower().endswith((".xlsx", ".xls")):
        workbook = pd.ExcelFile(io.BytesIO(raw))
        sheet = "in" if "in" in workbook.sheet_names else workbook.sheet_names[0]
        return [(f"{name}:{sheet}", pd.read_excel(io.BytesIO(raw), sheet_name=sheet, dtype=str))]
    return [(name, _read_csv_bytes(raw, name))]


def _classify_frames(frames: list[tuple[str, pd.DataFrame]]) -> tuple[pd.DataFrame | None, pd.DataFrame | None]:
    leads = None
    production = None
    missing_details: list[str] = []
    for name, frame in frames:
        columns = set(frame.columns)
        if LEAD_COLUMNS.issubset(columns):
            leads = frame
        elif _is_production_frame(columns):
            production = frame
        else:
            missing_details.append(f"{name}: não corresponde a leads nem produção")
    if leads is None:
        raise SourceFormatError(
            "Base de leads não encontrada. Colunas obrigatórias: "
            + ", ".join(sorted(LEAD_COLUMNS))
        )
    return leads, production


def _find_production_frame(frames: list[tuple[str, pd.DataFrame]]) -> pd.DataFrame | None:
    for _, frame in frames:
        if _is_production_frame(set(frame.columns)):
            return frame
    return None


def read_sources(
    source: Path | bytes,
    production_source: Path | bytes | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame | None]:
    if isinstance(source, Path):
        frames = _read_path(source)
        source_name = source.name
    else:
        frames = _read_bytes(source, "upload")
        source_name = "upload"

    leads, production = _classify_frames(frames)
    if production_source is not None:
        extra_frames = (
            _read_path(production_source)
            if isinstance(production_source, Path)
            else _read_bytes(production_source, "production_upload")
        )
        production = _find_production_frame(
            [(f"{source_name}:{name}", frame) for name, frame in extra_frames]
        )
        if production is None:
            raise SourceFormatError(
                "Base de produção não encontrada. Colunas obrigatórias: "
                + ", ".join(sorted(PRODUCTION_REQUIRED_COLUMNS))
                + ", e uma data em "
                + " ou ".join(PRODUCTION_DATE_COLUMNS)
            )
    return leads, production


def merge_lead_frames(frames: list[pd.DataFrame]) -> pd.DataFrame:
    """Combine lead extracts, keeping the latest record per Lead ID and retaining a valid CPF."""
    if not frames:
        raise SourceFormatError("Nenhuma base de leads foi informada.")

    combined = pd.concat(frames, ignore_index=True, sort=False)
    if "Lead.leadId" not in combined.columns:
        return combined

    combined = combined.copy()
    combined["_source_order"] = range(len(combined))
    combined["_merge_key"] = combined["Lead.leadId"].fillna("").astype(str).str.strip()
    combined.loc[combined["_merge_key"].eq(""), "_merge_key"] = pd.NA
    if "Lead.atualizadoEm" in combined.columns:
        combined["_updated_at"] = _parse_datetime(combined["Lead.atualizadoEm"])
    else:
        combined["_updated_at"] = pd.NaT

    valid_cpf_rows = combined[
        combined["_merge_key"].notna() & combined["Lead.cpf"].map(_normalize_cpf).notna()
    ]
    valid_cpfs = (
        valid_cpf_rows.sort_values(["_updated_at", "_source_order"], kind="stable", na_position="first")
        .drop_duplicates("_merge_key", keep="last")
        .set_index("_merge_key")["Lead.cpf"]
    )

    identified = combined[combined["_merge_key"].notna()]
    identified = (
        identified.sort_values(["_updated_at", "_source_order"], kind="stable", na_position="first")
        .drop_duplicates("_merge_key", keep="last")
    )
    unidentified = combined[combined["_merge_key"].isna()]
    result = pd.concat([identified, unidentified], ignore_index=True, sort=False)
    restored_cpf = result["_merge_key"].map(valid_cpfs)
    result.loc[restored_cpf.notna(), "Lead.cpf"] = restored_cpf[restored_cpf.notna()]
    result = result.sort_values("_source_order", kind="stable")
    return result.drop(columns=["_source_order", "_merge_key", "_updated_at"], errors="ignore").reset_index(drop=True)


def read_store_dimension(path: Path | None) -> dict[str, str]:
    """Read only store code and display name from a private dimension export."""
    if path is None:
        return {}
    required = {"cod_loja_atual", "nome_loja"}
    try:
        dimension = pd.read_csv(
            path,
            dtype=str,
            encoding="utf-8-sig",
            sep=None,
            engine="python",
            usecols=lambda column: column in required,
        )
    except (OSError, UnicodeError, pd.errors.ParserError) as error:
        raise SourceFormatError(f"Não foi possível ler a dimensão de lojas: {error}") from error
    missing = required - set(dimension.columns)
    if missing:
        raise SourceFormatError("Colunas ausentes na dimensão de lojas: " + ", ".join(sorted(missing)))

    dimension = dimension.copy()
    dimension["_store_code"] = dimension["cod_loja_atual"].map(_normalize_store_code)
    dimension["_store_name"] = dimension["nome_loja"].fillna("").astype(str).str.strip()
    dimension = dimension[dimension["_store_code"].notna() & dimension["_store_name"].ne("")]
    return (
        dimension.drop_duplicates(["_store_code", "_store_name"])
        .drop_duplicates("_store_code", keep="first")
        .set_index("_store_code")["_store_name"]
        .to_dict()
    )


def _parse_datetime(series: pd.Series) -> pd.Series:
    parsed = pd.to_datetime(series, errors="coerce", utc=True)
    return parsed.dt.tz_convert("America/Sao_Paulo").dt.tz_localize(None)


def _parse_local_datetime(series: pd.Series) -> pd.Series:
    """Parse dates from operational reports without shifting date-only values."""
    parsed = pd.to_datetime(series, errors="coerce")
    if getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_convert("America/Sao_Paulo").dt.tz_localize(None)
    return parsed


def _as_bool(series: pd.Series) -> pd.Series:
    return series.astype(str).str.strip().str.lower().isin({"1", "1.0", "true", "sim", "s"})


def _contract_id(value: Any) -> str | None:
    digits = _clean_number(value)
    return digits if digits and set(digits) != {"0"} else None


def _normalize_store_code(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    raw = str(value).strip()
    if not raw or raw.lower() in {"nan", "none", "nat"}:
        return None
    try:
        number = Decimal(raw.replace(",", "."))
        if number.is_finite() and number == number.to_integral_value():
            return str(int(number))
    except InvalidOperation:
        pass
    normalized = re.sub(r"\s+", "", raw).upper()
    return normalized or None


def _region_from_uf(value: Any) -> str:
    uf = str(value).strip().upper()
    regions = {
        "Norte": {"AC", "AP", "AM", "PA", "RO", "RR", "TO"},
        "Nordeste": {"AL", "BA", "CE", "MA", "PB", "PE", "PI", "RN", "SE"},
        "Centro-Oeste": {"DF", "GO", "MT", "MS"},
        "Sudeste": {"ES", "MG", "RJ", "SP"},
        "Sul": {"PR", "RS", "SC"},
    }
    for region, states in regions.items():
        if uf in states:
            return region
    return "Sem informação"


def _empty_production_frame(columns: list[str]) -> pd.DataFrame:
    return pd.DataFrame(columns=columns)


def _build_view(
    origin: str,
    leads: pd.DataFrame,
    cohort: pd.DataFrame,
    matched_postlead: pd.DataFrame | None,
    origin_summary: pd.DataFrame,
    production_available: bool,
    production_financial_available: bool,
    store_options: pd.DataFrame,
) -> DashboardView:
    lead_scope = leads if origin == ALL_ORIGINS else leads[leads["_origin"] == origin]
    cohort_scope = cohort if origin == ALL_ORIGINS else cohort[cohort["_origin"] == origin]
    postlead_scope = (
        matched_postlead
        if origin == ALL_ORIGINS or matched_postlead is None
        else matched_postlead[matched_postlead["_origin"] == origin]
    )

    unique_valid = int(cohort_scope["_cpf"].nunique())
    invalid_records = int(lead_scope["_cpf"].isna().sum())
    if not production_available:
        postlead_cpfs = None
        conversion_rate = None
        contracts = None
        released_value = None
        average_ticket = None
        postlead_contracts = pd.DataFrame()
    else:
        postlead_cpfs = int(postlead_scope["_cpf"].nunique()) if postlead_scope is not None else 0
        conversion_rate = postlead_cpfs / unique_valid if unique_valid else 0.0
        postlead_contracts = (
            postlead_scope[postlead_scope["_contract_id"].notna()].drop_duplicates("_contract_id")
            if postlead_scope is not None and production_financial_available
            else pd.DataFrame()
        )
        if production_financial_available:
            contracts = int(postlead_contracts["_contract_id"].nunique())
            released_value = float(postlead_contracts["_released_value"].sum())
            average_ticket = released_value / contracts if contracts else 0.0
        else:
            contracts = None
            released_value = None
            average_ticket = None

    kpis = {
        "lead_records": int(len(lead_scope)),
        "unique_valid_cpfs": unique_valid,
        "invalid_or_missing_cpf_records": invalid_records,
        "production_postlead_cpfs": postlead_cpfs,
        "conversion_rate": conversion_rate,
        "contracts": contracts,
        "released_value": released_value,
        "average_ticket": average_ticket,
    }

    if not production_financial_available or postlead_contracts.empty:
        product = _empty_production_frame(["produto", "contratos", "valor_liberado"])
        region = _empty_production_frame(["regiao", "contratos", "valor_liberado"])
        scope = _empty_production_frame([
            "data_entrada", "produto", "regiao", "uf", "franqueado", "loja_codigo", "loja",
            "contratos", "valor_liberado",
        ])
    else:
        product = (
            postlead_contracts.groupby("_product", dropna=False)
            .agg(contratos=("_contract_id", "nunique"), valor_liberado=("_released_value", "sum"))
            .reset_index()
            .rename(columns={"_product": "produto"})
        )
        region = (
            postlead_contracts.groupby("_region", dropna=False)
            .agg(contratos=("_contract_id", "nunique"), valor_liberado=("_released_value", "sum"))
            .reset_index()
            .rename(columns={"_region": "regiao"})
        )
        scope = (
            postlead_contracts.groupby(
                ["_lead_date", "_product", "_region", "_uf", "_franchise", "_store_code", "_store_name"],
                dropna=False,
            )
            .agg(contratos=("_contract_id", "nunique"), valor_liberado=("_released_value", "sum"))
            .reset_index()
            .rename(columns={
                "_lead_date": "data_entrada",
                "_product": "produto",
                "_region": "regiao",
                "_uf": "uf",
                "_franchise": "franqueado",
                "_store_code": "loja_codigo",
                "_store_name": "loja",
            })
        )

    postlead_ids = set(cohort_scope.loc[cohort_scope["_cpf"].isin(
        postlead_scope["_cpf"] if postlead_scope is not None else []
    ), "_cpf"])
    date_columns = [
        "data_entrada", "lead_records", "unique_valid_cpfs", "invalid_or_missing_cpf_records",
        "unmapped_origin_records", "cpfs_pos_lead", "taxa_pos_lead",
    ]
    if lead_scope.empty:
        daily_frame = pd.DataFrame(columns=date_columns)
    else:
        dated_leads = lead_scope[lead_scope["_cohort_date"].notna()].copy()
        dated_leads["_is_invalid_cpf"] = dated_leads["_cpf"].isna().astype(int)
        dated_leads["_is_unmapped_origin"] = dated_leads["_origin"].eq(UNKNOWN_ORIGIN).astype(int)
        daily_records = (
            dated_leads.groupby("_cohort_date", dropna=False)
            .agg(
                lead_records=("_row_order", "size"),
                invalid_or_missing_cpf_records=("_is_invalid_cpf", "sum"),
                unmapped_origin_records=("_is_unmapped_origin", "sum"),
            )
            .reset_index()
            .rename(columns={"_cohort_date": "data_entrada"})
        )
        daily_cohort = cohort_scope[cohort_scope["_lead_date"].notna()].copy()
        daily_cohort["_has_postlead"] = daily_cohort["_cpf"].isin(postlead_ids).astype(int)
        daily_cpfs = (
            daily_cohort.groupby("_lead_date", dropna=False)
            .agg(unique_valid_cpfs=("_cpf", "nunique"), cpfs_pos_lead=("_has_postlead", "sum"))
            .reset_index()
            .rename(columns={"_lead_date": "data_entrada"})
        )
        daily_frame = daily_records.merge(daily_cpfs, on="data_entrada", how="outer")
        for column in ["lead_records", "unique_valid_cpfs", "invalid_or_missing_cpf_records", "unmapped_origin_records", "cpfs_pos_lead"]:
            daily_frame[column] = daily_frame[column].fillna(0).astype(int)
        daily_frame["taxa_pos_lead"] = daily_frame["cpfs_pos_lead"] / daily_frame["unique_valid_cpfs"].replace(0, 1)
        daily_frame = daily_frame.reindex(columns=date_columns).sort_values("data_entrada").reset_index(drop=True)

    without_postlead = cohort_scope[~cohort_scope["_cpf"].isin(postlead_ids)]
    if without_postlead.empty:
        reasons = pd.DataFrame(columns=["data_entrada", "categoria", "leads"])
    else:
        reasons = (
            without_postlead.assign(_reason=without_postlead["_reason"].fillna("Sem informação"))
            .groupby(["_lead_date", "_reason"], dropna=False)
            .size()
            .reset_index(name="leads")
            .rename(columns={"_lead_date": "data_entrada", "_reason": "categoria"})
            .sort_values(["data_entrada", "leads"], ascending=[True, False])
        )

    return DashboardView(
        kpis=kpis,
        daily=daily_frame,
        reasons=reasons,
        production_by_product=product,
        production_by_region=region,
        production_scope=scope,
        origin_summary=origin_summary,
        store_options=store_options,
    )


def build_dashboard_data(
    leads: pd.DataFrame,
    production: pd.DataFrame | None,
    origin_mapping: Mapping[str, str],
    store_mapping: Mapping[str, str] | None = None,
) -> DashboardData:
    missing_lead_columns = LEAD_COLUMNS - set(leads.columns)
    if missing_lead_columns:
        raise SourceFormatError("Colunas de leads ausentes: " + ", ".join(sorted(missing_lead_columns)))

    prepared = leads.copy()
    prepared["_cpf"] = prepared["Lead.cpf"].map(_normalize_cpf)
    prepared["_lead_datetime"] = _parse_datetime(prepared["Lead.criadoEm"])
    prepared["_lead_date"] = prepared["_lead_datetime"].dt.normalize()
    prepared["_origin_phone"] = prepared["Lead.numeroWhatsappOrigem"].map(_normalize_phone)
    prepared["_origin"] = prepared["_origin_phone"].map(origin_mapping)
    missing_origin = prepared["_origin"].isna()
    agenda_origin = prepared.get("Lead.origem", pd.Series(index=prepared.index, dtype=str)).astype(str).str.lower().eq("agenda-mais")
    prepared.loc[missing_origin & agenda_origin, "_origin"] = "agenda-mais"
    prepared["_origin"] = prepared["_origin"].fillna(UNKNOWN_ORIGIN)
    prepared["_reason"] = prepared.get("Lead.motivo", pd.Series(index=prepared.index, dtype=str))
    prepared["_row_order"] = range(len(prepared))

    valid = prepared[prepared["_cpf"].notna()].sort_values(["_lead_datetime", "_row_order"])
    cohort = valid.drop_duplicates("_cpf", keep="first").copy()

    # A pessoa fica atribuída à origem do primeiro lead válido. Isso mantém
    # todos os registros repetidos do mesmo CPF no mesmo segmento e evita que
    # uma nova tentativa de contato altere a origem dos KPIs.
    first_origin_by_cpf = cohort.set_index("_cpf")["_origin"]
    prepared["_origin"] = prepared["_cpf"].map(first_origin_by_cpf).fillna(prepared["_origin"])
    first_cohort_date_by_cpf = cohort.set_index("_cpf")["_lead_date"]
    prepared["_cohort_date"] = prepared["_cpf"].map(first_cohort_date_by_cpf)
    prepared["_cohort_date"] = prepared["_cohort_date"].fillna(prepared["_lead_date"])

    prepared_production = None
    matched_postlead = None
    store_options = pd.DataFrame(columns=["franqueado", "loja_codigo", "loja"])
    if production is not None:
        production_columns = set(production.columns)
        missing_production_columns = PRODUCTION_REQUIRED_COLUMNS - production_columns
        production_date_column = next(
            (column for column in PRODUCTION_DATE_COLUMNS if column in production_columns),
            None,
        )
        if missing_production_columns or production_date_column is None:
            raise SourceFormatError(
                "A produção precisa de CPF, indicador de produção e uma data em "
                + " ou ".join(PRODUCTION_DATE_COLUMNS)
                + (": " + ", ".join(sorted(missing_production_columns)) if missing_production_columns else "")
            )
        prepared_production = production.copy()
        prepared_production["_cpf"] = prepared_production["do_cpf_cliente"].map(_normalize_cpf)
        prepared_production["_contract_date"] = _parse_local_datetime(
            prepared_production[production_date_column]
        ).dt.normalize()
        prepared_production["_is_production"] = _as_bool(prepared_production["ic_producao"])
        contract_column = prepared_production.get("nu_contrato", pd.Series(index=prepared_production.index, dtype=str))
        prepared_production["_contract_id"] = contract_column.map(_contract_id)
        value_column = next(
            (column for column in ("vl_liberado", "vl_producao_total", "vl_producao") if column in production_columns),
            None,
        )
        released_column = (
            prepared_production[value_column]
            if value_column
            else pd.Series(0, index=prepared_production.index)
        )
        prepared_production["_released_value"] = pd.to_numeric(released_column, errors="coerce").fillna(0.0)
        product_column = prepared_production.get("no_produto", pd.Series("Sem informação", index=prepared_production.index))
        prepared_production["_product"] = product_column.fillna("Sem informação").replace("", "Sem informação")
        store_code_column = prepared_production.get("co_loja_atual", pd.Series(index=prepared_production.index, dtype=str))
        prepared_production["_store_code"] = store_code_column.map(_normalize_store_code).fillna("Sem código")
        normalized_store_mapping = {
            normalized: str(name).strip()
            for code, name in (store_mapping or {}).items()
            if (normalized := _normalize_store_code(code)) and str(name).strip()
        }
        prepared_production["_store_name"] = prepared_production["_store_code"].map(normalized_store_mapping)
        prepared_production.loc[
            prepared_production["_store_code"].notna() & prepared_production["_store_name"].isna(),
            "_store_name",
        ] = "Nome indisponível"
        prepared_production.loc[
            prepared_production["_store_code"].eq("Sem código"), "_store_name"
        ] = "Código indisponível"
        franchise_column = prepared_production.get(
            "no_franqueado_atual", pd.Series("Sem informação", index=prepared_production.index)
        )
        prepared_production["_franchise"] = (
            franchise_column.fillna("").astype(str).str.strip().replace("", "Sem informação")
        )
        store_options = (
            prepared_production[["_franchise", "_store_code", "_store_name"]]
            .drop_duplicates()
            .rename(columns={"_franchise": "franqueado", "_store_code": "loja_codigo", "_store_name": "loja"})
            .sort_values(["franqueado", "loja", "loja_codigo"])
            .reset_index(drop=True)
        )
        uf_column_name = "no_cliente_uf" if "no_cliente_uf" in production_columns else "sg_uf"
        uf_column = prepared_production.get(uf_column_name, pd.Series("", index=prepared_production.index))
        prepared_production["_uf"] = (
            uf_column.fillna("").astype(str).str.strip().str.upper().replace("", "Sem informação")
        )
        prepared_production["_region"] = uf_column.map(_region_from_uf)
        effective = prepared_production[
            prepared_production["_is_production"]
            & prepared_production["_cpf"].notna()
            & prepared_production["_contract_date"].notna()
        ].copy()
        identified_contracts = effective[effective["_contract_id"].notna()].sort_values(
            ["_contract_date", "_contract_id"], kind="stable"
        ).drop_duplicates("_contract_id", keep="first")
        unidentified_contracts = effective[effective["_contract_id"].isna()]
        effective = pd.concat([identified_contracts, unidentified_contracts], ignore_index=True)
        matched = effective.merge(
            cohort[["_cpf", "_origin", "_lead_date"]],
            on="_cpf",
            how="inner",
        )
        matched_postlead = matched[matched["_contract_date"] >= matched["_lead_date"]].copy()

    origin_labels = sorted(prepared["_origin"].dropna().unique().tolist())
    origin_leads = (
        prepared[prepared["_cohort_date"].notna()]
        .groupby(["_origin", "_cohort_date"], dropna=False)
        .agg(leads=("_row_order", "size"))
        .reset_index()
        .rename(columns={"_cohort_date": "data_entrada"})
    )
    origin_cpfs = (
        cohort[cohort["_lead_date"].notna()]
        .groupby(["_origin", "_lead_date"], dropna=False)
        .agg(cpfs_utilizaveis=("_cpf", "nunique"))
        .reset_index()
        .rename(columns={"_lead_date": "data_entrada"})
    )
    origin_summary = origin_leads.merge(origin_cpfs, on=["_origin", "data_entrada"], how="outer")

    if matched_postlead is not None:
        origin_conversions = (
            matched_postlead[matched_postlead["_lead_date"].notna()]
            .groupby(["_origin", "_lead_date"], dropna=False)
            .agg(cpfs_pos_lead=("_cpf", "nunique"))
            .reset_index()
            .rename(columns={"_lead_date": "data_entrada"})
        )
        origin_summary = origin_summary.merge(origin_conversions, on=["_origin", "data_entrada"], how="outer")
        if production is not None and "nu_contrato" in production.columns:
            origin_contracts = matched_postlead[
                matched_postlead["_contract_id"].notna() & matched_postlead["_lead_date"].notna()
            ].drop_duplicates("_contract_id")
            origin_finance = (
                origin_contracts.groupby(["_origin", "_lead_date"], dropna=False)
                .agg(contratos=("_contract_id", "nunique"), valor_liberado=("_released_value", "sum"))
                .reset_index()
                .rename(columns={"_lead_date": "data_entrada"})
            )
            origin_summary = origin_summary.merge(origin_finance, on=["_origin", "data_entrada"], how="outer")
        else:
            origin_summary["contratos"] = None
            origin_summary["valor_liberado"] = None
    else:
        origin_summary["cpfs_pos_lead"] = None
        origin_summary["contratos"] = None
        origin_summary["valor_liberado"] = None

    origin_summary = origin_summary.rename(columns={"_origin": "origem"})
    for column in ["leads", "cpfs_utilizaveis"]:
        origin_summary[column] = origin_summary[column].fillna(0).astype(int)
    if matched_postlead is not None and production is not None and "nu_contrato" in production.columns:
        for column in ["cpfs_pos_lead", "contratos", "valor_liberado"]:
            origin_summary[column] = origin_summary[column].fillna(0)
        origin_summary["taxa_pos_lead"] = origin_summary["cpfs_pos_lead"] / origin_summary["cpfs_utilizaveis"].replace(0, 1)
        origin_summary["ticket_medio"] = origin_summary["valor_liberado"] / origin_summary["contratos"].replace(0, 1)
    else:
        if matched_postlead is None:
            origin_summary["cpfs_pos_lead"] = None
        else:
            origin_summary["cpfs_pos_lead"] = origin_summary["cpfs_pos_lead"].fillna(0)
        if matched_postlead is not None:
            origin_summary["taxa_pos_lead"] = (
                origin_summary["cpfs_pos_lead"]
                / origin_summary["cpfs_utilizaveis"].replace(0, 1)
            )
        else:
            origin_summary["taxa_pos_lead"] = None
        origin_summary["ticket_medio"] = None
    origin_summary = origin_summary[["data_entrada", "origem", "leads", "cpfs_utilizaveis", "cpfs_pos_lead", "taxa_pos_lead", "contratos", "valor_liberado", "ticket_medio"]].sort_values(["data_entrada", "origem"])
    views: dict[str, DashboardView] = {}
    for origin in [ALL_ORIGINS, *origin_labels]:
        selected_summary = origin_summary if origin == ALL_ORIGINS else origin_summary[origin_summary["origem"] == origin]
        views[origin] = _build_view(
            origin,
            prepared,
            cohort,
            matched_postlead,
            selected_summary.reset_index(drop=True),
            production is not None,
            production is not None and "nu_contrato" in production.columns,
            store_options,
        )

    lead_dates = prepared["_lead_date"].dropna()
    data_quality = {
        "lead_records": int(len(prepared)),
        "unique_valid_cpfs": int(cohort["_cpf"].nunique()),
        "invalid_or_missing_cpf_records": int(prepared["_cpf"].isna().sum()),
        "unmapped_origin_records": int((prepared["_origin"] == UNKNOWN_ORIGIN).sum()),
    }
    return DashboardData(
        views=views,
        data_quality=data_quality,
        period_start=lead_dates.min().date().isoformat() if not lead_dates.empty else None,
        period_end=lead_dates.max().date().isoformat() if not lead_dates.empty else None,
    )


def select_view(data: DashboardData, origin: str) -> DashboardView:
    if origin not in data.views:
        raise KeyError(f"Origem não disponível: {origin}")
    return data.views[origin]
