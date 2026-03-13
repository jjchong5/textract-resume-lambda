"""
AWS Lambda function: Extract Name, Email, Skills from resume PDFs using Textract.
Triggered by S3 upload of a PDF. Writes CSV to a specified output bucket (env OUTPUT_BUCKET).
Python 3.13
"""

import csv
import io
import os
import re
from collections import defaultdict
from urllib.parse import unquote_plus

import boto3

# Field headers for output CSV
CSV_HEADERS = ["Name", "Email", "Skills"]

# Keys to match (case-insensitive) for each field when parsing Textract key-value pairs
NAME_KEYS = ("name", "full name", "candidate name", "applicant")
EMAIL_KEYS = ("email", "e-mail", "email address", "e-mail address")
SKILLS_KEYS = ("skills", "technical skills", "key skills", "core competencies", "expertise")

# Regex to detect email in value text when key is ambiguous
EMAIL_PATTERN = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")

# Section headers that typically follow Skills (stop collecting skills at these)
SKILLS_STOP_HEADERS = ("education", "experience", "work experience", "employment", "references", "certifications", "summary", "professional summary", "objective")


def get_text(block: dict, block_map: dict) -> str:
    """Extract text from a block by following CHILD relationships to WORD blocks."""
    if block is None:
        return ""
    text_parts = []
    for rel in block.get("Relationships", []):
        if rel["Type"] != "CHILD":
            continue
        for child_id in rel.get("Ids", []):
            child = block_map.get(child_id)
            if not child:
                continue
            if child["BlockType"] == "WORD":
                text_parts.append(child.get("Text", ""))
            elif child["BlockType"] == "SELECTION_ELEMENT":
                if child.get("SelectionStatus") == "SELECTED":
                    text_parts.append("X")
    return " ".join(text_parts).strip()


def find_value_block(key_block: dict, value_map: dict) -> dict | None:
    """Find the VALUE block associated with a KEY block."""
    for rel in key_block.get("Relationships", []):
        if rel["Type"] == "VALUE":
            for value_id in rel.get("Ids", []):
                if value_id in value_map:
                    return value_map[value_id]
    return None


def get_block_map(blocks: list) -> dict:
    """Build id -> block map from Textract blocks."""
    return {b["Id"]: b for b in blocks}


def get_kv_map(blocks: list) -> tuple[dict, dict, dict]:
    """Build key_map, value_map, and block_map from Textract blocks."""
    key_map = {}
    value_map = {}
    block_map = get_block_map(blocks)
    for bid, block in block_map.items():
        if block.get("BlockType") != "KEY_VALUE_SET":
            continue
        if "KEY" in block.get("EntityTypes", []):
            key_map[bid] = block
        else:
            value_map[bid] = block
    return key_map, value_map, block_map


def get_lines_from_blocks(blocks: list) -> list[str]:
    """
    Extract reading-ordered text lines from LINE blocks. Uses block order when
    geometry is missing; otherwise sorts by top then left for reading order.
    """
    block_map = get_block_map(blocks)
    line_blocks = [b for b in blocks if b.get("BlockType") == "LINE"]
    if not line_blocks:
        return []

    def sort_key(b: dict) -> tuple[float, float]:
        box = b.get("Geometry", {}).get("BoundingBox") or {}
        top = box.get("Top", 0)
        left = box.get("Left", 0)
        return (top, left)

    line_blocks.sort(key=sort_key)
    return [get_text(b, block_map).strip() for b in line_blocks if get_text(b, block_map).strip()]


def get_kv_relationships(key_map: dict, value_map: dict, block_map: dict) -> dict[str, list[str]]:
    """Build key -> list of values from key_map and value_map."""
    kvs = defaultdict(list)
    for key_block in key_map.values():
        value_block = find_value_block(key_block, value_map)
        key_text = get_text(key_block, block_map).strip().lower()
        val_text = get_text(value_block, block_map).strip() if value_block else ""
        if key_text and (val_text or key_text):
            kvs[key_text].append(val_text)
    return dict(kvs)


def search_kvs(kvs: dict, search_keys: tuple[str, ...]) -> str:
    """Return first value whose key matches any of search_keys (substring, case-insensitive)."""
    for doc_key, values in kvs.items():
        for sk in search_keys:
            if sk in doc_key or doc_key in sk:
                if values:
                    return values[0].strip()
    return ""


def extract_email_from_values(kvs: dict) -> str:
    """Search all values for a substring that matches email pattern; return the first match."""
    for key_text, values in kvs.items():
        for v in values:
            match = EMAIL_PATTERN.search(v)
            if match:
                return match.group(0)
    return ""


def is_valid_email(value: str) -> bool:
    """Return True only if value contains a valid email (e.g. user@domain.tld)."""
    return bool(value and EMAIL_PATTERN.search(value))


def extract_email(kvs: dict) -> str:
    """
    Extract email: prefer value from a key matching EMAIL_KEYS only if that value
    looks like an email; otherwise scan all values for an email pattern.
    (Textract often links "Email" key to wrong text, so we validate.)
    """
    candidate = search_kvs(kvs, EMAIL_KEYS)
    if is_valid_email(candidate):
        match = EMAIL_PATTERN.search(candidate)
        return match.group(0) if match else ""
    return extract_email_from_values(kvs)


# --- Line-based extraction (fallback when form key-value pairs are missing) ---


def extract_name_from_lines(lines: list[str]) -> str:
    """Use first substantial line as name (typical resume layout)."""
    for line in lines:
        s = line.strip()
        if not s:
            continue
        if len(s) > 200:
            continue
        return s
    return ""


def extract_email_from_lines(lines: list[str]) -> str:
    """First email-like substring in any line."""
    for line in lines:
        match = EMAIL_PATTERN.search(line)
        if match:
            return match.group(0)
    return ""


def extract_skills_from_lines(lines: list[str]) -> str:
    """Find a line containing 'skills' and take following lines until next section."""
    skills_parts = []
    in_skills = False
    for line in lines:
        stripped = line.strip()
        lower = stripped.lower()
        if not in_skills:
            if any(h in lower for h in ("skills", "technical skills", "key skills", "core competencies")):
                in_skills = True
                if not re.match(r"^skills\s*$|^technical skills\s*$|^key skills\s*$", lower):
                    skills_parts.append(stripped)
            continue
        if any(lower == h or lower.startswith(h + " ") for h in SKILLS_STOP_HEADERS):
            break
        if stripped:
            skills_parts.append(stripped)
    return " ".join(skills_parts).strip() if skills_parts else ""


def extract_fields_from_blocks(blocks: list, lines: list[str] | None = None) -> dict[str, str]:
    """
    Extract Name, Email, Skills. Uses form key-value pairs when present and valid,
    then falls back to line-based extraction (name = first line, email = regex,
    skills = section after "Skills").
    """
    key_map, value_map, block_map = get_kv_map(blocks)
    kvs = get_kv_relationships(key_map, value_map, block_map)
    if lines is None:
        lines = get_lines_from_blocks(blocks)

    name = search_kvs(kvs, NAME_KEYS) or extract_name_from_lines(lines)
    email = extract_email(kvs) or extract_email_from_lines(lines)
    skills = search_kvs(kvs, SKILLS_KEYS) or extract_skills_from_lines(lines)

    return {"Name": name or "", "Email": email or "", "Skills": skills or ""}


def pdf_basename_to_csv_key(s3_key: str) -> str:
    """Convert input PDF key to output CSV key (same path, .csv extension)."""
    key = unquote_plus(s3_key)
    base, _ = os.path.splitext(key)
    return f"{base}.csv"


def build_csv_row(fields: dict[str, str]) -> str:
    """Build one row of CSV with headers and one data row; return string."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(CSV_HEADERS)
    writer.writerow([fields.get(h, "") for h in CSV_HEADERS])
    return buffer.getvalue()


def lambda_handler(event: dict, context: object) -> dict:
    """
    Entry point for Lambda. Expects S3 event with bucket and object key (PDF).
    Writes CSV with Name, Email, Skills to the bucket in env OUTPUT_BUCKET, key = same path with .csv.
    """
    print("Lambda invoked. Event keys:", list(event.keys()))

    output_bucket = os.environ.get("OUTPUT_BUCKET", "").strip()
    if not output_bucket:
        print("OUTPUT_BUCKET environment variable is not set")
        return {"statusCode": 500, "body": "OUTPUT_BUCKET not configured"}
    print(f"Output bucket: {output_bucket}")

    # Parse S3 event (support both event bridge and s3 trigger formats)
    records = event.get("Records", [])
    if not records:
        print("No Records in event. Full event:", event)
        return {"statusCode": 400, "body": "No S3 records in event"}

    s3 = boto3.client("s3")
    textract = boto3.client("textract")

    for record in records:
        try:
            # S3 trigger: record['s3']['bucket']['name'], record['s3']['object']['key']
            bucket = record.get("s3", {}).get("bucket", {}).get("name")
            key = record.get("s3", {}).get("object", {}).get("key")
            if not bucket or not key:
                print("Missing bucket or key in record:", record)
                continue

            key = unquote_plus(key)
            if not key.lower().endswith(".pdf"):
                print("Skipping non-PDF object:", key)
                continue

            print(f"Processing PDF: s3://{bucket}/{key}")

            # Call Textract
            try:
                response = textract.analyze_document(
                    Document={"S3Object": {"Bucket": bucket, "Name": key}},
                    FeatureTypes=["FORMS"],
                )
            except Exception as e:
                print(f"Textract analyze_document failed: {e}")
                raise

            blocks = response.get("Blocks", [])
            print(f"Textract returned {len(blocks)} blocks")

            lines = get_lines_from_blocks(blocks)
            print(f"Extracted {len(lines)} lines for fallback (name/email/skills)")

            fields = extract_fields_from_blocks(blocks, lines)
            print("Extracted fields:", fields)

            csv_content = build_csv_row(fields)
            out_key = pdf_basename_to_csv_key(key)
            print(f"Uploading CSV to s3://{output_bucket}/{out_key}")

            s3.put_object(
                Bucket=output_bucket,
                Key=out_key,
                Body=csv_content.encode("utf-8"),
                ContentType="text/csv",
            )
            print("CSV upload successful.")

        except Exception as e:
            print(f"Error processing record: {e}")
            raise

    return {"statusCode": 200, "body": "OK"}
