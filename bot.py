import os
import logging
import tempfile
import aiofiles
import requests
import tweepy
from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, MessageHandler, filters, ContextTypes
import pytz 

# --- 1. Setup and Configuration ---

# Load environment variables from .env file
load_dotenv()

# Configure logging
logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Constants
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
# Note: TARGET_CHANNEL_ID must be cast to an integer
try:
    TARGET_CHANNEL_ID = int(os.getenv("TARGET_CHANNEL_ID", 0))
except (TypeError, ValueError):
    TARGET_CHANNEL_ID = 0
    logger.error("TARGET_CHANNEL_ID is missing or invalid in .env file.")

FILTER_TAG = os.getenv("FILTER_TAG", "").strip()
TWEET_CHARACTER_LIMIT = 280

# X (Twitter) Credentials
X_API_KEY = os.getenv("X_API_KEY")
X_API_SECRET = os.getenv("X_API_SECRET")
X_ACCESS_TOKEN = os.getenv("X_ACCESS_TOKEN")
X_ACCESS_TOKEN_SECRET = os.getenv("X_ACCESS_TOKEN_SECRET")
X_BEARER_TOKEN = os.getenv("X_BEARER_TOKEN")

# Global X clients (initialized later)
X_CLIENT = None
X_API_V1 = None

def init_x_clients():
    """Initializes Tweepy V2 Client (for posting) and V1 API (for media upload)."""
    global X_CLIENT, X_API_V1
    
    if not all([X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET, X_BEARER_TOKEN]):
        logger.error("One or more X (Twitter) credentials missing. Cannot initialize clients.")
        return

    try:
        # V2 Client (for posting tweets and threads)
        X_CLIENT = tweepy.Client(
            consumer_key=X_API_KEY,
            consumer_secret=X_API_SECRET,
            access_token=X_ACCESS_TOKEN,
            access_token_secret=X_ACCESS_TOKEN_SECRET,
            bearer_token=X_BEARER_TOKEN
        )
        logger.info("Successfully initialized Tweepy V2 Client.")

        # V1.1 API (required for media upload)
        auth = tweepy.OAuth1UserHandler(
            X_API_KEY, X_API_SECRET, X_ACCESS_TOKEN, X_ACCESS_TOKEN_SECRET
        )
        X_API_V1 = tweepy.API(auth)
        logger.info("Successfully initialized Tweepy V1.1 API for media upload.")

    except Exception as e:
        logger.error(f"Failed to initialize X (Twitter) clients. Check your credentials: {e}")
        X_CLIENT = None
        X_API_V1 = None


# --- 2. Utility Functions ---

def split_text_into_chunks(text: str, max_length: int) -> list[str]:
    """
    Splits a long string into chunks suitable for Twitter threading (max 280 chars).
    It attempts to break at natural points (spaces) to avoid cutting words.
    """
    if len(text) <= max_length:
        return [text]

    chunks = []
    
    # Process the text chunk by chunk
    while len(text) > 0:
        if len(text) <= max_length:
            chunks.append(text.strip())
            break
        
        # Try to find a space near the max_length limit
        split_point = text[:max_length].rfind(' ')
        
        if split_point == -1 or split_point < max_length // 2:
            # If no good space is found, or the split point is too far back,
            # we perform a hard split at the limit.
            split_point = max_length
        
        chunk = text[:split_point]
        chunks.append(chunk.strip())
        
        # Move the text pointer past the split point, trimming any leading space
        text = text[split_point:].lstrip()

    # Add thread numbering to the start of each chunk (except the first if it's the only one)
    if len(chunks) > 1:
        for i in range(len(chunks)):
            prefix = f"({i+1}/{len(chunks)}) "
            chunks[i] = prefix + chunks[i]

    # Re-check for any chunks exceeding the limit after adding the prefix
    # This might happen if a segment of text was exactly 280 chars long before prefix
    final_chunks = []
    for chunk in chunks:
        if len(chunk) > TWEET_CHARACTER_LIMIT:
             logger.warning(f"Chunk exceeded limit even after primary split: {chunk}")
             # In a production scenario, we'd need more complex logic here, 
             # but for now, we'll truncate the overage from the end.
             final_chunks.append(chunk[:TWEET_CHARACTER_LIMIT])
             logger.warning("Chunk truncated to fit limit.")
        else:
             final_chunks.append(chunk)

    return final_chunks


async def download_media(file_id: str, bot) -> str | None:
    """
    Downloads a Telegram file (photo or video thumbnail) to a temporary local path.
    Returns the path to the downloaded file.
    """
    try:
        # Get file object
        file = await bot.get_file(file_id)

        # Create a temporary file path
        temp_dir = tempfile.gettempdir()
        file_extension = os.path.splitext(file.file_path)[-1] if file.file_path else '.jpg'
        temp_path = os.path.join(temp_dir, f"{file_id}{file_extension}")

        # Download the file using requests (synchronous but fast enough for small files)
        file_url = file.file_path
        logger.info(f"Attempting to download file from Telegram URL.")
        response = requests.get(file_url)

        if response.status_code == 200:
            async with aiofiles.open(temp_path, 'wb') as f:
                await f.write(response.content)
            logger.info(f"Media successfully downloaded to {temp_path}")
            return temp_path
        else:
            logger.error(f"Failed to download file: HTTP {response.status_code}")
            return None

    except Exception as e:
        logger.error(f"Error during media download: {e}")
        return None

def upload_and_post_thread(text_chunks: list[str], media_path: str | None = None) -> bool:
    """
    Uploads media (if present) and posts the text chunks as an X (Twitter) thread.
    """
    if X_CLIENT is None or X_API_V1 is None:
        logger.error("X clients are not initialized. Cannot post.")
        return False
        
    try:
        media_id = None
        if media_path:
            logger.info(f"Uploading media file: {media_path}")
            # V1.1 API is used for media upload
            media = X_API_V1.media_upload(media_path)
            media_id = media.media_id
            logger.info(f"Media uploaded successfully. Media ID: {media_id}")

        last_tweet_id = None
        for i, tweet_text in enumerate(text_chunks):
            
            # For the first tweet (i=0), include the media (X allows media only in the first tweet of a thread)
            media_ids = [media_id] if i == 0 and media_id else None
            
            logger.info(f"Posting chunk {i+1}...")

            # Use exponential backoff for API calls
            retries = 3
            for attempt in range(retries):
                try:
                    response = X_CLIENT.create_tweet(
                        text=tweet_text,
                        media_ids=media_ids,
                        in_reply_to_tweet_id=last_tweet_id # Links the new tweet to the previous one
                    )
                    
                    last_tweet_id = response.data['id']
                    logger.info(f"Tweet {i+1} posted successfully! ID: {last_tweet_id}")
                    break # Success, break out of retry loop
                except tweepy.errors.TooManyRequests as e:
                    delay = 2 ** attempt
                    logger.warning(f"Rate limit hit. Retrying in {delay} seconds...")
                    if attempt < retries - 1:
                        import time
                        time.sleep(delay)
                    else:
                        raise e # Re-raise if final attempt fails
        
        return True

    except tweepy.errors.TweepyException as e:
        logger.error(f"X (Twitter) API Error: Failed to post tweet thread: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error during tweet process: {e}")
        return False
    finally:
        # Clean up the temporary file
        if media_path and os.path.exists(media_path):
            os.remove(media_path)
            logger.info(f"Cleaned up temporary file: {media_path}")


# --- 3. Telegram Handler ---

async def channel_post_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles incoming channel posts and triggers the tweet process."""
    post = update.channel_post
    
    # Check if the post originated from the target channel and the ID is valid
    if post is None or post.chat_id != TARGET_CHANNEL_ID or TARGET_CHANNEL_ID == 0:
        return

    logger.info(f"Received new channel post (ID: {post.message_id}) from channel {post.chat_id}")

    # --- 3.1. Extract Content ---
    text_content = ""
    media_file_id = None

    # Get text from message or caption
    if post.text:
        text_content = post.text
    elif post.caption:
        text_content = post.caption
    
    # Handle photo (take the largest size/last element in the photo array)
    if post.photo:
        media_file_id = post.photo[-1].file_id
    # Handle video (get the thumbnail)
    elif post.video and post.video.thumb:
        media_file_id = post.video.thumb.file_id
    # Handle document/GIF (get the thumbnail)
    elif post.document and post.document.thumb:
        media_file_id = post.document.thumb.file_id

    # --- 3.2. Filtering ---
    if FILTER_TAG:
        if not text_content or not text_content.startswith(FILTER_TAG):
            logger.info(f"Post skipped. Does not start with required filter tag: '{FILTER_TAG}'")
            return
        
        # Remove the filter tag from the text before tweeting
        text_content = text_content[len(FILTER_TAG):].strip()
    
    if not text_content and not media_file_id:
        logger.info("Post skipped: No tweetable content (text or media) found.")
        return

    # --- 3.3. Process and Tweet ---
    media_path = None
    if media_file_id:
        media_path = await download_media(media_file_id, context.bot)

    # Split text content into thread chunks
    text_chunks = split_text_into_chunks(text_content, TWEET_CHARACTER_LIMIT)

    # If there is no text content but there is media, send a single tweet with an empty string as text.
    if not text_chunks and media_path:
        text_chunks = [""]

    logger.info(f"Content ready. {len(text_chunks)} chunk(s) to tweet. Media attached: {media_path is not None}")

    # Post the content
    success = upload_and_post_thread(text_chunks, media_path)

    if success:
        logger.info("✅ Post successfully bridged to X (Twitter).")
    else:
        logger.error("❌ Failed to bridge post to X (Twitter). Check API keys and permissions.")


# --- 4. Main Application Setup ---

def main() -> None:
    """Starts the Telegram bot application."""
    if not TELEGRAM_BOT_TOKEN or TARGET_CHANNEL_ID == 0:
        logger.error("Missing TELEGRAM_BOT_TOKEN or TARGET_CHANNEL_ID in .env file. Please check .env.example.")
        return
        
    init_x_clients()
    if X_CLIENT is None:
        logger.error("Cannot start bot without functional X (Twitter) credentials.")
        return

    # Create the Application and pass it your bot's token.
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    # Register the handler for channel posts
    # filters.Chat(TARGET_CHANNEL_ID) ensures we only listen to the specified channel
    app.add_handler(
        MessageHandler(
            filters.ALL & filters.Chat(TARGET_CHANNEL_ID), 
            channel_post_handler, 
            block=False
        )
    )

    logger.info("Bot is running and listening for channel posts...")
    
    # Start the bot, using polling for continuous operation
    app.run_polling(poll_interval=1.0)

if __name__ == '__main__':
    # Ensure temporary directory exists
    tempfile.gettempdir()
    main()
