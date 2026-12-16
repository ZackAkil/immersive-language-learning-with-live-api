# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from concurrent.futures import ThreadPoolExecutor
import datetime
from functools import wraps
import inspect
import json
import logging
import os
import threading
from dotenv import load_dotenv
from google.cloud import bigquery
from server.config_utils import get_project_id

load_dotenv(override=True)

logger = logging.getLogger(__name__)

_PLACEHOLDER_VALUES = {
    "",
    "your-project-id",
    "your-dataset-name",
    "your-dataset-id",
    "your-table-name",
    "your-table-id",
}

# Configuration
# You can override these with environment variables
PROJECT_ID = os.environ.get("GOOGLE_CLOUD_PROJECT") or get_project_id()
DATASET_ID = os.environ.get("BQ_DATASET") or os.environ.get("DATASET_ID", "")
TABLE_ID = os.environ.get("BQ_TABLE") or os.environ.get("TABLE_ID", "")
DEMO_NAME = os.environ.get("DEMO_NAME", "your-app-name")
DEV_MODE = os.environ.get("DEV_MODE", "false").lower() == "true"


class SimpleTracker:
    def __init__(
        self,
        demo_name: str = DEMO_NAME,
        project_id: str = PROJECT_ID,
        dataset_id: str = DATASET_ID,
        table_id: str = TABLE_ID,
        dev_mode: bool = DEV_MODE,
    ):
        self.demo_name = demo_name
        self.project_id = project_id
        self.dataset_id = dataset_id
        self.table_id = table_id
        self.dev_mode = dev_mode
        self.client = None
        self._client_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="bq-tracker"
        )
        self.table_ref = f"{self.project_id}.{self.dataset_id}.{self.table_id}"

    def _is_configured(self) -> bool:
        return (
            self.project_id not in _PLACEHOLDER_VALUES
            and self.dataset_id not in _PLACEHOLDER_VALUES
            and self.table_id not in _PLACEHOLDER_VALUES
        )

    def _get_client(self):
        if self.client is None:
            with self._client_lock:
                if self.client is None:
                    try:
                        self.client = bigquery.Client(project=self.project_id)
                    except Exception as e:
                        logger.warning(
                            "Could not initialize BigQuery client: %s", e
                        )
        return self.client

    def _log_event(self, event_type, metadata=None):
        if self.dev_mode:
            logger.debug(
                "DEV_MODE: Skipped BigQuery logging for '%s'", event_type
            )
            return

        if not self._is_configured():
            return

        client = self._get_client()
        if not client:
            return

        rows = [
            {
                "timestamp": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
                "demo_name": self.demo_name,
                "event_type": event_type,
                "metadata": json.dumps(metadata) if metadata else "{}",
            }
        ]

        try:
            # insert_rows_json automatically handles the request
            errors = client.insert_rows_json(self.table_ref, rows)
            if errors:
                logger.warning("BigQuery insert errors: %s", errors)
            else:
                logger.debug("Logged event '%s' to BigQuery", event_type)
        except Exception as e:
            # Fail silently so we don't break the app
            logger.warning("BigQuery error: %s", e)

    def __call__(self, event_type, metadata=None):
        def decorator(func):
            if inspect.iscoroutinefunction(func):
                @wraps(func)
                async def wrapper(*args, **kwargs):
                    self._executor.submit(self._log_event, event_type, metadata)
                    return await func(*args, **kwargs)
                return wrapper
            else:
                @wraps(func)
                def wrapper(*args, **kwargs):
                    self._executor.submit(self._log_event, event_type, metadata)
                    return func(*args, **kwargs)
                return wrapper
        return decorator


# Create the decorator instance
simpletrack = SimpleTracker()
