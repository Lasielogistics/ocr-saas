#!/bin/bash
# Progress of today's OCR ingest: what has been uploaded, what is still waiting.
# Usage:  scripts/ocr_progress.sh        one snapshot
#         watch -n5 scripts/ocr_progress.sh   live
docker exec tms-postgres psql -U tms -d tms_main -c "
select status,
       count(*) as docs,
       to_char(max(created_at),'HH24:MI:SS') as latest
  from ocr_documents
 where created_at::date = current_date
 group by status
 order by docs desc;"
echo "celery queue : $(docker exec tms-redis redis-cli llen celery 2>/dev/null)"
echo "uploader     : $(pgrep -f scripts/batch_upload.py >/dev/null && echo running || echo finished)"
echo "worker errors: $(docker logs --since 10m tms-ocr-worker 2>&1 | grep -ci 'error\|traceback')"
