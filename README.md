# Textract Resume Lambda

AWS Lambda function (Python 3.13) that:

1. Is triggered when a PDF resume is uploaded to an S3 bucket
2. Runs Textract `analyze_document` with FORMS to extract key–value pairs
3. Extracts **Name**, **Email**, and **Skills** (by matching common resume labels)
4. Writes a CSV with headers to a **specified output bucket**; filename matches the PDF (e.g. `resume.pdf` → `resume.csv`)

## CSV output

- Headers: `Name`, `Email`, `Skills`
- One data row per PDF
- Written to the bucket set in **OUTPUT_BUCKET**
- CSV key = same path as the input PDF with `.csv` extension (e.g. `resume.pdf` → `resume.csv`)

## Deployment

1. **Package**: Zip `lambda_function.py` (and optionally install `boto3` into the zip if not using the default Lambda runtime layer).

2. **Runtime**: Set Lambda runtime to **Python 3.13** (or 3.12 if 3.13 is not available in your region).

3. **Environment**: Set **OUTPUT_BUCKET** to the S3 bucket name where CSVs should be written (required).

4. **IAM**: Lambda execution role must have:
   - `s3:GetObject` on the **input** bucket (for reading PDFs)
   - `s3:PutObject` on the **output** bucket (OUTPUT_BUCKET)
   - `textract:AnalyzeDocument`

5. **Trigger**: Add an S3 trigger for the **input** bucket, event type **Object created (all)**, prefix/suffix optional (e.g. suffix `.pdf` to only process PDFs).

6. **Timeout**: Set to at least 60 seconds for larger PDFs.

## Error handling and debugging

- Invalid or missing S3 records return 400 and log the event.
- Non-PDF objects are skipped (logged).
- Textract and S3 errors are logged and re-raised so the invocation fails and can be retried.
- `print` statements log to CloudWatch for debugging (bucket, key, block count, extracted fields, output key).
