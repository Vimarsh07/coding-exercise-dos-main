from fastapi import FastAPI, File, UploadFile, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import re
from typing import List, Dict, Any, Optional
from datetime import datetime
import os
import logging
from contextlib import asynccontextmanager
from io import BytesIO

import pandas as pd
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
from openai import OpenAI
import json

# -------------------------------------------------------------------
# Logging & config
# -------------------------------------------------------------------
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger("production_parser")

MONGODB_URL = os.getenv(
    "MONGODB_URL",
    "mongodb://admin:pass1234@localhost:27017/production?authSource=admin",
)

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
AI_PARSER_ENABLED = bool(OPENAI_API_KEY)

# OpenAI client (separate from Mongo client)
openai_client: Optional[OpenAI] = None
if AI_PARSER_ENABLED:
    openai_client = OpenAI(api_key=OPENAI_API_KEY)
    logger.info("AI-based parsing enabled via OpenAI")
else:
    logger.info("AI-based parsing disabled (no OPENAI_API_KEY)")

# Mongo client
mongo_client: Optional[AsyncIOMotorClient] = None
db = None


# -------------------------------------------------------------------
# Lifespan
# -------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    global mongo_client, db
    try:
        mongo_client = AsyncIOMotorClient(MONGODB_URL)
        db = mongo_client.production
        await mongo_client.server_info()
        logger.info("Connected to MongoDB successfully")
    except Exception as e:
        logger.error(f"Failed to connect to MongoDB: {e}")

    yield

    if mongo_client:
        mongo_client.close()
        logger.info("Disconnected from MongoDB")


# -------------------------------------------------------------------
# FastAPI app
# -------------------------------------------------------------------
app = FastAPI(
    title="Production Planning Parser API",
    description="API for parsing and managing production planning data",
    version="1.0.0",
    lifespan=lifespan,
)

origins = os.getenv("CORS_ORIGINS", "http://localhost:3000").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# -------------------------------------------------------------------
# Helpers
# -------------------------------------------------------------------
def sanitize_for_mongo(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: sanitize_for_mongo(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_mongo(v) for v in obj]
    if isinstance(obj, pd.Series):
        return {str(k): sanitize_for_mongo(v) for k, v in obj.items()}
    if isinstance(obj, pd.Timestamp):
        return obj.to_pydatetime()
    return obj


def detect_header_row(df: pd.DataFrame, max_scan_rows: int = 10) -> int:
    """Pick the row with the most non-null cells as the header row."""
    scan_limit = min(max_scan_rows, len(df))
    best_row = 0
    best_non_null = -1
    for idx in range(scan_limit):
        non_null = df.iloc[idx].count()
        if non_null > best_non_null:
            best_non_null = non_null
            best_row = idx
    return best_row


def normalize_header(h: Any) -> str:
    if h is None:
        return ""
    return str(h).strip()


def parse_date_to_iso(value: Any) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        # dayfirst=True for 08-02-26 / 23.01.2026 style dates
        dt = pd.to_datetime(value, errors="coerce", dayfirst=True)
        if pd.isna(dt):
            return None
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None


def parse_quantity(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        if isinstance(value, str):
            v = value.replace(",", "").strip()
            return float(v) if v else None
        return float(value)
    except Exception:
        return None


def derive_status_from_dates(dates: Dict[str, Optional[str]], today_iso: str) -> Optional[str]:
    """
    Simple rule-based status:
    - If no valid dates: None
    - If latest date < today -> 'completed'
    - If shipping-like date exists:
        * if shipping_date < today -> 'completed'
        * elif any earlier stage date < today -> 'in_production'
        * else -> 'pending'
    - Otherwise:
        * if all dates > today -> 'pending'
        * if some dates <= today and some > today -> 'in_production'
    """
    if not dates:
        return None

    parsed_dates = []
    for k, v in dates.items():
        if not v:
            continue
        try:
            parsed_dates.append((k.lower(), datetime.fromisoformat(v)))
        except Exception:
            continue

    if not parsed_dates:
        return None

    today = datetime.fromisoformat(today_iso)

    # Identify shipping-like date
    shipping_candidates = [
        (k, d)
        for k, d in parsed_dates
        if "ship" in k
        or "handover" in k
        or "ex_fac" in k
        or "ex factory" in k
        or "delivery" in k
        or "ex-fac" in k
    ]
    shipping_date = min(shipping_candidates, key=lambda x: x[1])[1] if shipping_candidates else None

    all_dates = [d for _, d in parsed_dates]
    latest = max(all_dates)

    # If everything is in the past, assume completed
    if latest < today:
        return "completed"

    # If we have a shipping date, use that
    if shipping_date:
        if shipping_date < today:
            return "completed"
        # Anything before shipping that is already in the past -> in production
        if any(d <= today for (k, d) in parsed_dates if ("ship" not in k and "handover" not in k)):
            return "in_production"
        # All stages including shipping are in future
        return "pending"

    # No clear shipping date
    if all(d > today for d in all_dates):
        return "pending"
    if any(d <= today for d in all_dates) and any(d > today for d in all_dates):
        return "in_production"

    return None


from typing import List

def detect_group_like_columns(df: pd.DataFrame) -> List[str]:
    """
    Detect columns that behave like 'group headers':
    - Values repeat over consecutive rows
    - There are gaps (NaNs) that should inherit the value from above

    Examples: style, fabric, supplier, buyer, season, ship date, etc.
    """
    n_rows = len(df)
    if n_rows == 0:
        return []

    group_cols: set[str] = set()

    # 1) Semantic candidates by header keyword
    keyword_candidates: set[str] = set()
    for col in df.columns:
        norm = normalize_header(col).lower()
        if any(
            kw in norm
            for kw in [
                "style",
                "fabric",
                "colour",
                "color",
                "supplier",
                "buyer",
                "customer",
                "season",
                "program",
                "article",
                "ship",
                "handover",
                "ex-fac",
                "ex fac",
                "ex factory",
            ]
        ):
            keyword_candidates.add(col)

    # 2) Statistically detect slowly-changing / repeating columns
    for col in df.columns:
        series_or_df = df[col]

        # Duplicate column name -> DataFrame; skip for group detection
        if isinstance(series_or_df, pd.DataFrame):
            logger.debug(
                "Column %s appears multiple times (DataFrame); skipping in group detection",
                col,
            )
            continue

        series = series_or_df  # this is a Series

        # number of non-null cells (INT, not Series)
        non_null = int(series.notna().sum())
        if non_null == 0:
            continue

        non_null_ratio = non_null / n_rows
        if non_null_ratio < 0.05:
            # almost empty; not interesting
            continue

        unique_non_null = int(series.dropna().nunique())
        if unique_non_null == 0:
            continue

        # If almost every non-null is unique, it's not a grouped field
        repetition_ratio = unique_non_null / non_null  # 0 => all same; 1 => all different
        if repetition_ratio > 0.5:
            continue

        # Average run length of same value after forward-fill
        filled = series.ffill()
        run_changes = int((filled != filled.shift()).sum())
        avg_run_len = non_null / max(run_changes, 1)

        # If values typically appear in runs >1 row, treat as group-like
        if avg_run_len > 1.2:
            group_cols.add(col)

    # 3) Merge semantic keyword columns
    group_cols |= keyword_candidates

    logger.debug("Detected group-like columns: %s", list(group_cols))
    return list(group_cols)


def normalize_stage_name(name: str) -> str:
    """
    Map messy stage names to consistent snake_case keys.
    Handles synonyms and falls back to a sanitized version
    of the original header.
    """
    if not name:
        return ""

    s = str(name).strip().lower()

    # Canonical stages used in dashboard / status logic
    if "fabric" in s:
        return "fabric"
    if "cut" in s:
        return "cutting"
    if "sew" in s or "stitch" in s:
        return "sewing"
    if (
        "ship" in s
        or "handover" in s
        or "ex fac" in s
        or "ex-fac" in s
        or "ex_factory" in s
        or "ex factory" in s
        or "delivery" in s
        or "despatch" in s
        or "dispatch" in s
    ):
        return "shipping"

    # Other common production stages
    if "size set" in s or "sizeset" in s or "size-set" in s:
        return "size_set"
    if "feeding" in s:
        return "feeding"
    if "vap" in s or "value added" in s:
        return "vap"
    if "wash" in s:
        return "washing"
    if "emb" in s or "embroidery" in s:
        return "embroidery"
    if "pack" in s:
        return "packing"
    if "poly" in s and "bag" in s:
        return "poly_bag"
    if "carton" in s or "ctn" in s:
        return "carton"

    # Fallback: snake_case from whatever header we got
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s or "stage"

def llm_parse_row(raw_row: Dict[str, Any], today_iso: str) -> Dict[str, Any]:
    """
    AI-first parser:
    - Given a raw row dict, ask the LLM to emit normalized JSON:
      order_number, style, fabric, color, quantity, status, stages.
    - Status is derived by the LLM and then optionally refined by dates.
    """
    logger.debug("LLM parse – incoming raw_row keys=%s", list(raw_row.keys()))

    if not AI_PARSER_ENABLED or openai_client is None:
        raise RuntimeError(
            "LLM parser is disabled. Set OPENAI_API_KEY and ensure OpenAI client is initialized."
        )

    try:
        system_prompt = (
            "You are an expert production planning data parser for apparel manufacturing.\n"
            "You receive one Excel row at a time as a JSON object mapping column headers to values.\n"
            "Your job is to normalize it into a clean JSON structure for a dashboard.\n\n"
            "Rules:\n"
            "1. Extract these core fields if present:\n"
            "   - order_number: purchase order / job / IO number\n"
            "   - style: style code for the garment\n"
            "   - fabric: fabric specification\n"
            "   - color: color description or color code\n"
            "   - quantity: numeric ORDER quantity (not stage quantities).\n"
            "     If multiple quantity-like columns exist, prefer ones whose header contains\n"
            "     'order qty', 'po qty', 'total qty', 'qty' without stage words like cutting/feeding.\n"
            "2. Detect milestone or stage dates from any columns. Stage names can vary and include\n"
            "   things like: Fabric, Size Set, Cutting, Feeding, VAP (value added process), Washing,\n"
            "   Packing, QA, Shipping, Handover, Ex-factory, Delivery, etc.\n"
            "   - Represent them under `stages` as an object where each key is a stage name and the\n"
            "     value is an object with a `planned_date` field in ISO format.\n"
            "   - Use snake_case keys derived from the column meaning, for example:\n"
            "       'Fabric'     -> 'fabric'\n"
            "       'Cutting'    -> 'cutting'\n"
            "       'Size Set'   -> 'size_set'\n"
            "       'Feeding'    -> 'feeding'\n"
            "       'VAP'        -> 'vap'\n"
            "       'Ex-Fac Date'-> 'shipping'\n"
            "3. For the 4 canonical stages used by the dashboard summary – `fabric`, `cutting`,\n"
            "   `sewing`, `shipping` – prefer to use exactly these keys when you see matching concepts.\n"
            "   You may also include additional stages like `size_set`, `feeding`, `vap`, `packing`, etc.\n"
            "4. Derive a high-level `status` field, one of exactly:\n"
            "   - \"pending\": all relevant stage dates are in the future relative to today\n"
            "   - \"in_production\": early stages are on/before today, and at least one later stage\n"
            "     is still in the future\n"
            "   - \"delayed\": some stage or final shipping date was planned before today but there\n"
            "     is no clear indication of completion or shipping\n"
            "   - \"completed\": the order appears shipped/delivered/completed\n"
            "   If you cannot determine a status, use null (do NOT invent a new label).\n"
            
            "5. Use the reference `today_date` given in the user message. Compare stage dates to this.\n"
            "6. All dates you output MUST be in ISO format YYYY-MM-DD.\n"
            "7. Always output valid JSON only, no extra commentary.\n"
            "8. In these sheets, some columns are written once for a group of rows and left blank below "
            "   (for example style, fabric, supplier, buyer, ship date, etc.). In the parsed row you "
            "   receive, those blanks have already been forward-filled on the backend, so you can assume "
            "   that any non-empty value shown applies to this specific order line.\n"

        )

        user_prompt = (
            f"today_date: {today_iso}\n\n"
            "Here is one raw row from a production planning sheet.\n"
            "Keys are column headers, values are the cell contents:\n"
            f"{json.dumps(raw_row, default=str)}\n\n"
            "Return a JSON object with this exact schema:\n"
            "{\n"
            "  \"order_number\": string or null,\n"
            "  \"style\": string or null,\n"
            "  \"fabric\": string or null,\n"
            "  \"color\": string or null,\n"
            "  \"quantity\": number or null,\n"
            "  \"status\": \"pending\" | \"in_production\" | \"delayed\" | \"completed\" | null,\n"
            "  \"stages\": {\n"
            "     \"<stage_name>\": {\"planned_date\": \"YYYY-MM-DD\" or null},\n"
            "     ...\n"
            "  }\n"
            "}\n"
        )

        logger.debug(
            "LLM prompt (truncated): %s ...", user_prompt[:600].replace("\n", " ")
        )

        resp = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.0,
        )

        content = resp.choices[0].message.content
        logger.debug("LLM raw content: %s", content)

        parsed = json.loads(content)

        order_number = parsed.get("order_number")
        style = parsed.get("style")
        fabric = parsed.get("fabric")
        color = parsed.get("color")
        quantity = parsed.get("quantity")
        status = parsed.get("status")
        stages = parsed.get("stages") or parsed.get("dates") or {}

        quantity = parse_quantity(quantity)

        # Flatten stages into {stage_name: iso_date}
        dates: Dict[str, Optional[str]] = {}
        if isinstance(stages, dict):
            for stage_name, stage_val in stages.items():
                date_val = None
                if isinstance(stage_val, dict):
                    date_val = stage_val.get("planned_date") or stage_val.get("date")
                else:
                    date_val = stage_val

                iso = parse_date_to_iso(date_val)
                norm_name = normalize_stage_name(stage_name)

                # Last one wins if there are multiple columns mapped to same stage
                dates[norm_name] = iso

        result = {
            "order_number": str(order_number) if order_number not in (None, "") else None,
            "style": str(style) if style not in (None, "") else None,
            "fabric": str(fabric) if fabric not in (None, "") else None,
            "color": str(color) if color not in (None, "") else None,
            "quantity": quantity,
            "status": status,
            "dates": dates,
        }

        # Fallback: if LLM didn't give a valid status, derive from dates
        if result["status"] not in {"pending", "in_production", "delayed", "completed"}:
            derived = derive_status_from_dates(result["dates"], today_iso)
            result["status"] = derived

        logger.debug("LLM parsed row (final): %s", result)
        return result

    except Exception as e:
        logger.exception("LLM parsing failed")
        # Let the caller handle this (upload will return 500)
        raise


def parse_production_sheet(file_bytes: bytes, filename: str) -> List[Dict[str, Any]]:
    """
    AI-first parser:
    - Detect header row per sheet.
    - Build raw row dict (header -> cell value).
    - Call llm_parse_row() for each row.
    """
    if not AI_PARSER_ENABLED:
        raise RuntimeError(
            "AI_PARSER_ENABLED is False. Set OPENAI_API_KEY before uploading files."
        )

    items: List[Dict[str, Any]] = []
    excel = pd.read_excel(BytesIO(file_bytes), sheet_name=None)

    today_iso = datetime.utcnow().strftime("%Y-%m-%d")

    for sheet_name, df in excel.items():
        if df.empty:
            continue

        header_row_idx = detect_header_row(df)
        header = df.iloc[header_row_idx].tolist()
        logger.debug(
            "Processing sheet=%s header_row=%s header=%s",
            sheet_name,
            header_row_idx,
            header,
        )

        df_data = df.iloc[header_row_idx + 1 :].reset_index(drop=True)
        df_data.columns = header

        # 🔹 Detect and forward-fill grouped columns (style, fabric, supplier, common dates, etc.)
        group_like_cols = detect_group_like_columns(df_data)
        if group_like_cols:
            logger.debug(
                "Forward-filling group-like columns on sheet %s: %s",
                sheet_name,
                group_like_cols,
            )
            df_data[group_like_cols] = df_data[group_like_cols].ffill()

        # 🔹 Then iterate rows normally, now with explicit values on each row
        for row_idx, row in df_data.iterrows():
            row_dict = dict(row)
            if all(pd.isna(v) for v in row_dict.values()):
                continue

            raw_row: Dict[str, Any] = {}
            for col, value in row_dict.items():
                col_name = normalize_header(col)
                raw_row[col_name] = (
                    None if (isinstance(value, float) and pd.isna(value)) else value
                )

            logger.debug(
                "Sheet=%s row_index=%s raw_row_sample=%s",
                sheet_name,
                row_idx,
                {k: raw_row[k] for k in list(raw_row.keys())[:8]},
            )

            parsed = llm_parse_row(raw_row, today_iso)

            if not (parsed.get("order_number") or parsed.get("style") or parsed.get("quantity")):
                logger.debug(
                    "Skipping row sheet=%s row_index=%s – no key fields in parsed=%s",
                    sheet_name,
                    row_idx,
                    parsed,
                )
                continue

            doc: Dict[str, Any] = {
                "source_file": filename,
                "sheet_name": sheet_name,
                "row_index": int(row_idx),
                "order_number": parsed.get("order_number"),
                "style": parsed.get("style"),
                "fabric": parsed.get("fabric"),
                "color": parsed.get("color"),
                "quantity": parsed.get("quantity"),
                "status": parsed.get("status"),
                "dates": parsed.get("dates") or {},
                "raw": raw_row,
                "created_at": datetime.utcnow(),
                "updated_at": datetime.utcnow(),
            }

            items.append(doc)
    return items


# -------------------------------------------------------------------
# Routes
# -------------------------------------------------------------------
@app.get("/")
async def root():
    return {
        "message": "Production Planning Parser API",
        "status": "running",
        "version": "1.0.0",
    }


@app.get("/health")
async def health_check():
    try:
        if mongo_client:
            await mongo_client.server_info()
            mongo_status = "connected"
        else:
            mongo_status = "disconnected"
    except Exception:
        mongo_status = "error"

    return {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "mongodb": mongo_status,
        "ai_parser_enabled": AI_PARSER_ENABLED,
    }


@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    if not file.filename.endswith((".xlsx", ".xls")):
        raise HTTPException(
            status_code=400,
            detail="Invalid file type. Please upload an Excel file (.xlsx or .xls)",
        )

    if db is None:
        raise HTTPException(status_code=500, detail="Database not initialized")

    content = await file.read()

    try:
        parsed_items = parse_production_sheet(content, file.filename)
    except Exception as e:
        logger.exception("Failed to parse Excel file")
        raise HTTPException(status_code=500, detail=f"Failed to parse Excel: {e}")

    if not parsed_items:
        return JSONResponse(
            status_code=200,
            content={
                "message": "File parsed but no production items were found",
                "filename": file.filename,
                "status": "no_items",
                "total_items": 0,
            },
        )

    collection = db.production_items
    await collection.delete_many({"source_file": file.filename})

    sanitized_items = [sanitize_for_mongo(doc) for doc in parsed_items]
    result = await collection.insert_many(sanitized_items)
    inserted_count = len(result.inserted_ids)

    return JSONResponse(
        status_code=200,
        content={
            "message": "File processed successfully",
            "filename": file.filename,
            "status": "processed",
            "total_items": len(parsed_items),
            "inserted_items": inserted_count,
        },
    )


@app.get("/api/production-items")
async def get_production_items(
    skip: int = 0,
    limit: int = 100,
    style: Optional[str] = None,
    status: Optional[str] = None,
    source_file: Optional[str] = None,
):
    if db is None:
        raise HTTPException(status_code=500, detail="Database not initialized")

    collection = db.production_items
    query: Dict[str, Any] = {}

    if style:
        query["style"] = {"$regex": style, "$options": "i"}
    if status:
        query["status"] = {"$regex": f"^{status}$", "$options": "i"}
    if source_file:
        query["source_file"] = source_file

    total = await collection.count_documents(query)

    cursor = (
        collection.find(query)
        .skip(max(skip, 0))
        .limit(min(limit, 500))
        .sort("created_at", -1)
    )

    items: List[Dict[str, Any]] = []
    async for doc in cursor:
        doc["id"] = str(doc["_id"])
        del doc["_id"]
        if isinstance(doc.get("created_at"), datetime):
            doc["created_at"] = doc["created_at"].isoformat()
        if isinstance(doc.get("updated_at"), datetime):
            doc["updated_at"] = doc["updated_at"].isoformat()
        items.append(doc)

    return {
        "items": items,
        "total": total,
        "skip": skip,
        "limit": limit,
    }


@app.get("/api/production-items/{item_id}")
async def get_production_item(item_id: str):
    if db is None:
        raise HTTPException(status_code=500, detail="Database not initialized")

    try:
        oid = ObjectId(item_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid item ID")

    collection = db.production_items
    doc = await collection.find_one({"_id": oid})

    if not doc:
        raise HTTPException(status_code=404, detail="Item not found")

    doc["id"] = str(doc["_id"])
    del doc["_id"]
    if isinstance(doc.get("created_at"), datetime):
        doc["created_at"] = doc["created_at"].isoformat()
    if isinstance(doc.get("updated_at"), datetime):
        doc["updated_at"] = doc["updated_at"].isoformat()

    return doc


@app.delete("/api/production-items/{item_id}")
async def delete_production_item(item_id: str):
    if db is None:
        raise HTTPException(status_code=500, detail="Database not initialized")

    try:
        oid = ObjectId(item_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid item ID")

    collection = db.production_items
    result = await collection.delete_one({"_id": oid})

    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Item not found")

    return {
        "message": f"Item {item_id} deleted successfully",
        "id": item_id,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
