from pymongo import MongoClient, ASCENDING, DESCENDING, ReturnDocument, UpdateOne
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Set
from src.config import Config
from src.logging_config import get_category_logger

# Use a category logger for database logs
logger = get_category_logger("database")
from src.database.schemas import (
    ContentItemSchema,
    ChannelSchema,
    TelegramUserSchema,
    KeywordSchema,
    RssFeedSchema,
    JobSchema,
)

AGE_THRESHOLD_MINUTES = 60
MAX_AGE_THRESHOLD_HOURS = 24

class Database:
    """
    Handles all interactions with MongoDB for the content pipeline.
    """

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(Database, cls).__new__(cls)
            cls._instance.client = MongoClient(Config.MONGO_URI)
            try:
                cls._instance.client.admin.command("ping")
                logger.info("✅ Database ping successful.")
            except Exception as e:
                logger.warning(
                    f"⚠️ Database ping failed: {e} — connection will be retried lazily by MongoClient."
                )
            cls._instance.db = cls._instance.client["content_pipeline"]
            cls._instance.channels = cls._instance.db["channels"]
            cls._instance.content_items = cls._instance.db["content_items"]
            cls._instance.keywords = cls._instance.db["keywords"]
            cls._instance.telegram_users = cls._instance.db["telegram_users"]
            cls._instance.digests = cls._instance.db["digests"]
            cls._instance.context_store = cls._instance.db["context_store"]
            cls._instance.rss_feeds = cls._instance.db["rss_feeds"]
            cls._instance.jobs = cls._instance.db["jobs"]
            cls._instance._create_indexes()
            logger.info("✅ Database initialized and indexes ensured.")
        return cls._instance

    def _create_indexes(self):
        self.channels.create_index([("is_active", ASCENDING)])
        self.content_items.create_index(
            [
                ("status", ASCENDING),
                ("priority", DESCENDING),
                ("added_at", ASCENDING),
            ]
        )
        self.content_items.create_index([("channel_username", ASCENDING)])
        self.keywords.create_index(
            [("is_active", DESCENDING), ("last_checked_at", DESCENDING)]
        )
        self.rss_feeds.create_index(
            [("is_active", DESCENDING), ("last_checked_at", ASCENDING)]
        )
        self.jobs.create_index([("job_url", ASCENDING)], unique=True)
        self.jobs.create_index(
            [("status", ASCENDING), ("published_time", DESCENDING)]
        )
        self.jobs.create_index(
            [("status", ASCENDING), ("processing_started_at", ASCENDING)]
        )
        self.jobs.create_index(
            [("status", ASCENDING), ("location", ASCENDING), ("job_type", ASCENDING)],
            sparse=True
        )
        self.jobs.create_index([("status", ASCENDING), ("category", ASCENDING)])
        logger.debug(
            "Indexes ensured on channels, content_items, and keywords collections."
        )

    def get_undigested_items_for_digest(self, 
                                    max_items: int = 25, 
                                    hours_back: int = 48,
                                    min_per_platform: int = 5) -> List[Dict]:
        """
        Selects a balanced set of completed, undigested content items for the next digest.

        Strategy:
        - Fetches items completed within the last `hours_back` hours.
        - Balances between Twitter and Instagram.
        - Prioritizes newer and higher-priority items.
        - Capped to `max_items` total.
        """

        cutoff_time = datetime.now(timezone.utc) - timedelta(hours=hours_back)
        
        query_base = {
            "status": "completed",
            "processed_at": {"$gte": cutoff_time},
            "is_digested": False,
        }

        # Fetch a mix of recent items by platform
        platforms = ["twitter", "instagram"]
        selected_items = []

        for platform in platforms:
            platform_query = {**query_base, "platform": platform}
            platform_items = list(
                self.content_items.find(platform_query)
                .sort([("priority", DESCENDING), ("processed_at", DESCENDING)])
                .limit(min_per_platform)
            )
            selected_items.extend(platform_items)
            logger.info(f"Selected {len(platform_items)} '{platform}' items for digest sample.")

        # Fill remaining slots with highest priority overall
        if len(selected_items) < max_items:
            remaining_slots = max_items - len(selected_items)
            fill_query = {**query_base, "platform": {"$nin": [i["platform"] for i in selected_items]}}
            filler_items = list(
                self.content_items.find(fill_query)
                .sort([("priority", DESCENDING), ("processed_at", DESCENDING)])
                .limit(remaining_slots)
            )
            selected_items.extend(filler_items)
            logger.info(f"Added {len(filler_items)} filler items from other platforms.")

        # Deduplicate and clip to max_items
        seen = set()
        final_items = []
        for item in selected_items:
            if item["_id"] not in seen:
                final_items.append(item)
                seen.add(item["_id"])
            if len(final_items) >= max_items:
                break

        logger.info(f"✅ Finalized {len(final_items)} items for daily digest.")
        return final_items


    def _dump_model(self, model):
        # Support both Pydantic v2 (model_dump) and v1 (dict)
        if hasattr(model, "model_dump"):
            return model.model_dump(by_alias=True)
        if hasattr(model, "dict"):
            return model.dict(by_alias=True)
        # Fallback: if it's already a dict
        if isinstance(model, dict):
            return model
        raise TypeError("Unsupported model type for dumping to dict.")

    # Telegram User Methods
    def add_telegram_user(self, user: TelegramUserSchema):
        """Adds a new Telegram user or updates their details if they already exist."""
        user_dict = self._dump_model(user)

        if "subscribed_at" in user_dict:
            del user_dict["subscribed_at"]

        self.telegram_users.update_one(
            {"_id": user.chat_id},
            {
                "$set": user_dict,
                "$setOnInsert": {"subscribed_at": datetime.now(timezone.utc)},
            },
            upsert=True,
        )
        logger.info(f"💾 Telegram user '{user.chat_id}' saved/updated.")

    def set_telegram_user_active_status(self, chat_id: int, is_active: bool):
        """Sets a user's active status (e.g., to False if they block the bot)."""
        self.telegram_users.update_one(
            {"_id": chat_id}, {"$set": {"is_active": is_active}}
        )
        status = "activated" if is_active else "deactivated"
        logger.info(f"User {chat_id} has been {status}.")

    def get_all_active_chat_ids(self) -> Set[int]:
        """Returns a set of all chat_ids for active users."""
        cursor = self.telegram_users.find({"is_active": True}, {"_id": 1})
        return {user["_id"] for user in cursor}

    def add_channel(self, channel: ChannelSchema):
        """Adds a new channel or updates an existing one."""
        channel_dict = self._dump_model(channel)
        channel_id = channel_dict.get("_id")
        if channel_id is None:
            raise ValueError("Channel object must provide an '_id' field.")

        self.channels.update_one(
            {"_id": channel_id}, {"$set": channel_dict}, upsert=True
        )
        logger.info(f"💾 Channel '{channel_id}' saved/updated.")

    def add_keyword(self, keyword: KeywordSchema):
        """Adds a new keyword or updates an existing one."""
        keyword_dict = self._dump_model(keyword)
        keyword_id = keyword_dict.get("_id")
        if keyword_id is None:
            raise ValueError("Keyword object must provide an '_id' field.")

        self.keywords.update_one(
            {"_id": keyword_id}, {"$set": keyword_dict}, upsert=True
        )
        logger.info(f"💾 Keyword '{keyword_id}' saved/updated.")

    def get_due_channels(self, platform: str = "instagram") -> List[ChannelSchema]:
        """Gets all active channels due for a check."""
        now = datetime.now(timezone.utc)
        query = {
            "platform": platform,
            "is_active": True,
            "$or": [
                {"last_checked_at": None},
                {
                    "$expr": {
                        "$lte": [
                            {
                                "$dateAdd": {
                                    "startDate": "$last_checked_at",
                                    "unit": "hour",
                                    "amount": {
                                        "$ifNull": ["$fetch_frequency_hours", 6]
                                    },
                                }
                            },
                            now,
                        ]
                    }
                },
            ],
        }
        channels = list(self.channels.find(query).sort("priority", DESCENDING))
        logger.info(
            f"get_due_channels: found {len(channels)} due '{platform}' channels."
        )
        return [ChannelSchema(**c) for c in channels]

    def filter_existing_ids(self, item_ids: List[str]) -> Set[str]:
        """
        Checks a list of item IDs against the database.
        Returns a set of the IDs that ALREADY EXIST.
        Args:
            item_ids: A list of post item IDs (e.g., ['Cq...','Cr...'])
        Returns:
            A set containing only the item IDs from the input list that
            are already present in the 'content_items' collection.
        """
        if not item_ids:
            return set()

        try:
            # The query finds all documents where the _id is in our list of item IDs.
            # The projection {'_id': 1} makes this very fast as it only returns the ID field.
            cursor = self.db.content_items.find({"_id": {"$in": item_ids}}, {"_id": 1})
            existing_codes = {item["_id"] for item in cursor}
            return existing_codes
        except Exception as e:
            logger.error(
                f"Failed to filter existing item IDs from database. Error: {e}"
            )
            return set()

    def update_channel_after_fetch(self, channel_id: str, last_item_id: Optional[str]):
        """Update channel with last fetch info."""
        if last_item_id is None:
            self.mark_channel_checked(channel_id)
            return

        self.channels.update_one(
            {"_id": channel_id},
            {
                "$set": {
                    "last_checked_at": datetime.now(timezone.utc),
                    "last_fetched_id": last_item_id,
                }
            },
        )

    def mark_channel_checked(self, channel_id: str):
        self.channels.update_one(
            {"_id": channel_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )

    def add_content_items(self, items: List[ContentItemSchema]) -> int:
        """Bulk insert content items if not already existing."""
        if not items:
            return 0

        operations = []
        for item in items:
            item_dict = self._dump_model(item)
            item_id = item_dict.get("_id")
            if item_id is None:
                logger.debug("Skipping content item without _id.")
                continue
            operations.append(
                UpdateOne({"_id": item_id}, {"$setOnInsert": item_dict}, upsert=True)
            )

        if not operations:
            return 0

        result = self.content_items.bulk_write(operations, ordered=False)
        inserted = getattr(result, "upserted_count", 0)
        logger.info(f"🆕 Added {inserted} new content items.")
        return inserted

    def update_channel_info(self, channel_id: str, info_dict: dict):
        """Updates a channel with rich data (followers, etc.)."""
        self.channels.update_one({"_id": channel_id}, {"$set": info_dict})
        logger.info(f"Updated @{channel_id} with new channel info.")

    def mark_channel_bootstrapped(
        self, channel_id: str, latest_shortcode: Optional[str]
    ):
        """Marks a channel as bootstrapped and sets its initial state."""
        update_data = {
            "is_bootstrapped": True,
            "last_checked_at": datetime.now(timezone.utc),
        }
        if latest_shortcode:
            update_data["last_fetched_id"] = latest_shortcode  # Use standardized field

        self.channels.update_one({"_id": channel_id}, {"$set": update_data})

    def claim_pending_item(self) -> Optional[Dict]:
        return self.content_items.find_one_and_update(
            {
                "status": "pending",
            },
            {
                "$set": {
                    "status": "processing",
                    "processed_at": datetime.now(timezone.utc),
                }
            },
            sort=[("priority", DESCENDING), ("added_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )

    def update_item_with_metadata(self, post_id: str, metadata: Dict):
        """
        Updates a content item with metadata fields after it has been downloaded.
        This is typically called by a worker process.
        """
        self.content_items.update_one({"_id": post_id}, {"$set": metadata})
        logger.info(f"📝 Updated item '{post_id}' with metadata.")

    def complete_item(
        self,
        post_id: str,
        final_report: str,
        structured_data: Dict,
        metadata: Dict,
        hashtags: list = None,
    ):
        update_fields = {
            "status": "completed",
            "final_summary_report": final_report,
            "structured_summary": structured_data,
            "processing_metadata": metadata,
            "processed_at": datetime.now(timezone.utc),
        }
        if hashtags is not None:
            update_fields["hashtags"] = hashtags

        self.content_items.update_one(
            {"_id": post_id},
            {"$set": update_fields},
        )

    def fail_item(self, post_id: str, error_message: str):
        self.content_items.update_one(
            {"_id": post_id},
            {"$set": {"status": "failed", "error_message": error_message}},
        )

    def get_all_channels(self) -> List[ChannelSchema]:
        """
        Returns all channels in the database as ChannelSchema objects.
        """
        return [ChannelSchema(**c) for c in self.channels.find({})]

    def cleanup_stuck_items(self, timeout_hours: int):
        one_hour_ago = datetime.now(timezone.utc) - timedelta(hours=timeout_hours)
        result = self.content_items.update_many(
            {"status": "processing", "processed_at": {"$lt": one_hour_ago}},
            {
                "$set": {
                    "status": "failed",
                    "error_message": "Job stuck in processing (timeout).",
                }
            },
        )
        if result.modified_count > 0:
            logger.warning(
                f"Janitor found and failed {result.modified_count} stuck jobs."
            )

    def get_due_keywords(self) -> List[KeywordSchema]:
        """Gets all active keywords that are due for a search."""
        now = datetime.now(timezone.utc)
        query = {
            "is_active": True,
            "$or": [
                {"last_checked_at": None},
                {
                    "$expr": {
                        "$lte": [
                            {
                                "$dateAdd": {
                                    "startDate": "$last_checked_at",
                                    "unit": "hour",
                                    "amount": "$fetch_frequency_hours",
                                }
                            },
                            now,
                        ]
                    }
                },
            ],
        }
        keywords = list(self.keywords.find(query).sort("priority", DESCENDING))
        logger.info(f"get_due_keywords: found {len(keywords)} due keywords.")
        return [KeywordSchema(**k) for k in keywords]

    def mark_keyword_checked(self, keyword_id: str):
        """Updates the last_checked_at timestamp for a keyword."""
        self.keywords.update_one(
            {"_id": keyword_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )

    def replace_channel_id(self, old_id: str, new_id: str) -> bool:
        """
        Safely change a channel's _id by copying the document to the new _id and deleting the old one.
        Returns True if replaced, False if not found.
        """
        old_doc = self.channels.find_one({"_id": old_id})
        if not old_doc:
            logger.warning(
                f"replace_channel_id: Channel with _id '{old_id}' not found."
            )
            return False
        old_doc["_id"] = new_id
        self.channels.insert_one(old_doc)
        self.channels.delete_one({"_id": old_id})
        logger.info(
            f"replace_channel_id: Changed channel _id from '{old_id}' to '{new_id}'."
        )
        return True
    
    def upsert_rss_feed(self, feed: RssFeedSchema) -> Optional[Dict]:
        """
        Inserts or updates an RSS feed record in the rss_feeds collection.
        Ensures unique feed IDs and keeps the record up to date.
        """
        data = feed.model_dump(by_alias=True)
        data["updated_at"] = datetime.now(timezone.utc)

        result = self.rss_feeds.find_one_and_update(
            {"_id": data["_id"]},
            {"$set": data},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )

        logger.info(f"📡 Upserted RSS feed: {feed.id} | Platform: {feed.platform} | Category: {feed.category}")
        return result

    
    def get_all_active_rss_feeds(self) -> List[RssFeedSchema]:
        """Gets all active RSS feeds from the database."""
        query = {"is_active": True}
        feeds = list(self.rss_feeds.find(query))
        logger.info(f"get_all_active_rss_feeds: found {len(feeds)} active feeds.")
        return [RssFeedSchema(**f) for f in feeds]

    def mark_rss_feed_checked(self, feed_id: str):
        """Updates the last_checked_at timestamp for an RSS feed."""
        self.rss_feeds.update_one(
            {"_id": feed_id},
            {"$set": {"last_checked_at": datetime.now(timezone.utc)}},
        )

    def add_jobs(self, jobs: List[JobSchema]) -> int:
        """Bulk insert new jobs if they don't already exist (based on job_url)."""
        if not jobs:
            return 0

        operations = []
        for job in jobs:
            job_dict = self._dump_model(job)
            job_id = job_dict.get("_id") # Use the ID we generated
            
            # Use job_url for uniqueness check
            job_url = job_dict.get("job_url")
            if not job_id or not job_url:
                logger.debug("Skipping job without _id or job_url.")
                continue

            operations.append(
                UpdateOne(
                    {"job_url": job_url}, # Uniqueness constraint
                    {"$setOnInsert": job_dict}, # Only insert if new
                    upsert=True
                )
            )

        if not operations:
            return 0

        result = self.jobs.bulk_write(operations, ordered=False)
        inserted = getattr(result, "upserted_count", 0)
        logger.info(f"🆕 Added {inserted} new jobs.")
        return inserted
    
    def get_digestbot_chat_history(self):
        """Fetches the stored Gemini chat history for DigestBot."""
        doc = self.context_store.find_one({"_id": "digestbot_chat"})
        if doc and "history" in doc:
            return doc["history"]
        return None

    def save_digestbot_chat_history(self, history):
        """Stores or updates the Gemini chat history for DigestBot."""
        self.context_store.update_one(
            {"_id": "digestbot_chat"},
            {"$set": {"history": history, "updated_at": datetime.now(timezone.utc)}},
            upsert=True
        )


    def update_job_status(self, job_id: str, new_status: str, error_message: Optional[str] = None):
        """
        Updates the status of a specific job (e.g., to 'failed' or 'processed').
        Optionally attaches an error message.
        """
        update_doc = {
            "status": new_status,
            "updated_at": datetime.now(timezone.utc)
        }
        if error_message:
            update_doc["error_message"] = error_message

        result = self.jobs.update_one(
            {"_id": job_id},
            {"$set": update_doc}
        )
        
        if result.matched_count:
            logger.info(f"Updated status for job {job_id} to '{new_status}'.")
        else:
            logger.warning(f"Could not find job {job_id} to update status.")

    def update_job_details(self, job_id: str, data_dict: Dict):
        """
        Updates a job with the extracted metadata from the AI worker.
        The data_dict should include the new status (e.g., 'processed')
        and the extracted fields (location, job_type, etc.).
        """
        
        if "updated_at" not in data_dict:
            data_dict["updated_at"] = datetime.now(timezone.utc)
        
        result = self.jobs.update_one(
            {"_id": job_id},
            {"$set": data_dict}
        )
        
        if result.matched_count:
            status = data_dict.get('status', 'unknown')
            logger.info(f"Updated details for job {job_id}. Status set to: {status}")
        else:
            logger.warning(f"Could not find job {job_id} to update details.")
    
    def unlock_job(self, job_id: str):
        """
        Resets a 'processing' job back to 'pending'.
        Used by the worker in an exception handler to release the job
        if the worker script itself crashes.
        """
        result = self.jobs.update_one(
            {"_id": job_id, "status": "processing"},
            {
                "$set": {"status": "pending"},
                "$unset": {"processing_started_at": "", "error_message": ""}
            }
        )
        if result.matched_count:
            logger.info(f"Unlocked job {job_id}, reset to 'pending'.")

    def get_and_lock_pending_job(self) -> Optional[JobSchema]:
        """
        Atomically finds and locks the "best" pending job using a
        BALANCED QUEUE strategy with a "smooth urgency" composite sort key.
        """
        
        max_retries = 5 
        for _ in range(max_retries):
            now = datetime.now(timezone.utc)
            
            # Cutoff for "too old" jobs (e.g., > 24h)
            max_age_cutoff_time = now - timedelta(hours=MAX_AGE_THRESHOLD_HOURS)
            
            # 1. Aggregation pipeline to find the *single* best job
            pipeline = [
                {
                    # Filter out "expired" jobs
                    "$match": {
                        "status": "pending",
                        "published_time": { "$gte": max_age_cutoff_time }
                    }
                },
                {
                    # Correlated subquery to count pending jobs in the same category
                    "$lookup": {
                        "from": "jobs", 
                        "let": {"job_category": "$category"},
                        "pipeline": [
                            {
                                "$match": {
                                    "$expr": {
                                        "$and": [
                                            {"$eq": ["$category", "$$job_category"]},
                                            {"$eq": ["$status", "pending"]},
                                            {"$gte": ["$published_time", max_age_cutoff_time]}
                                        ]
                                    }
                                }
                            },
                            {"$count": "count"}
                        ],
                        "as": "category_info"
                    }
                },
                {
                    # --- NEW $addFields ---
                    # Calculate category count, smooth urgency, and composite sort key
                    "$addFields": {
                        "category_pending_count": {
                            "$ifNull": [{"$arrayElemAt": ["$category_info.count", 0]}, 0]
                        },
                        
                        # Estimate age in minutes
                        "age_minutes": {
                            "$divide": [
                                {"$subtract": [now, "$published_time"]}, # Milliseconds
                                1000 * 60  # Milliseconds in one minute
                            ]
                        },
                        
                        # Smooth urgency: grows gradually from 0.0 -> 1.0
                        "urgency_score": {
                            "$cond": {
                                "if": {"$gte": ["$age_minutes", AGE_THRESHOLD_MINUTES]},
                                "then": 1.0, # Use 1.0 to ensure it's a float
                                "else": {
                                    "$divide": ["$age_minutes", AGE_THRESHOLD_MINUTES]
                                }
                            }
                        },
                        
                        # Composite sort key that blends all priorities
                        "sort_key": {
                            "$add": [
                                # 1. Primary sort: category count (lower is better)
                                {"$multiply": [10000000000000, "$category_pending_count"]},
                                
                                # 2. Secondary sort: urgency (higher is better)
                                #    We multiply by a negative so a higher score (1.0)
                                #    results in a smaller number.
                                {"$multiply": [-100000000000, "$urgency_score"]},
                                
                                # 3. Tertiary sort: published time (older is better)
                                #    This is a tie-breaker for jobs with identical
                                #    category counts and urgency scores.
                                {"$toLong": "$published_time"}
                            ]
                        }
                    }
                },
                {
                    # --- NEW $sort ---
                    # Simply sort by the composite key. Ascending (1) is correct.
                    "$sort": {
                        "sort_key": 1
                    }
                },
                {
                    "$limit": 1
                },
                {
                    "$project": {"_id": 1}
                }
            ]

            best_job_list = list(self.jobs.aggregate(pipeline))

            if not best_job_list:
                logger.info(f"No pending jobs found for locking (max age: {MAX_AGE_THRESHOLD_HOURS}h).")
                return None

            best_job_id = best_job_list[0]["_id"]

            # 2. Attempt to atomically lock *this specific job* (unchanged)
            locked_job_doc = self.jobs.find_one_and_update(
                {
                    "_id": best_job_id,
                    "status": "pending"
                },
                {
                    "$set": {
                        "status": "processing",
                        "processing_started_at": datetime.now(timezone.utc)
                    }
                },
                return_document=ReturnDocument.AFTER,
            )

            if locked_job_doc:
                logger.info(f"Locked job {locked_job_doc['_id']} for processing (Strategy: Smooth Urgency).")
                return JobSchema(**locked_job_doc)
            
            logger.warning(f"Race condition: Job {best_job_id} was locked by another worker. Retrying...")

        logger.error(f"Failed to lock a pending job after {max_retries} retries due to high contention.")
        return None

    def cleanup_stuck_jobs(self, timeout_hours: int = 1):
        """
        Finds jobs stuck in 'processing' for too long and resets them to 'failed'.
        This is a safety measure for worker crashes.
        """
        stuck_time = datetime.now(timezone.utc) - timedelta(hours=timeout_hours)
        
        result = self.jobs.update_many(
            {
                "status": "processing", 
                "processing_started_at": {"$lt": stuck_time}
            },
            {
                "$set": {
                    "status": "failed",
                    "error_message": "Job stuck in processing (timeout).",
                }
            },
        )
        if result.modified_count > 0:
            logger.warning(
                f"Janitor found and failed {result.modified_count} stuck jobs."
            )
            
    def clear_expired_jobs(self, days_old: int = 15):
        """
        Finds and permanently deletes jobs older than a specified number of days.
        """
        try:
            # 1. Calculate the cutoff date
            cutoff_date = datetime.now(timezone.utc) - timedelta(days=days_old)
            
            # 2. Define the filter for jobs older than the cutoff
            filter_query = {
                "published_time": {"$lt": cutoff_date}
            }
            
            # 3. Delete the matching documents
            logger.info(f"Janitor: Clearing jobs older than {days_old} days...")
            result = self.jobs.delete_many(filter_query)
            
            if result.deleted_count > 0:
                logger.info(
                    f"Janitor: Successfully cleared {result.deleted_count} expired jobs."
                )
            else:
                logger.info("Janitor: No expired jobs found to clear.")
            
            return result.deleted_count
            
        except Exception as e:
            logger.error(f"Janitor: Error during expired job cleanup: {e}", exc_info=True)
            return 0