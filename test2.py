from src.fetchers.twitter import TwitterDownloader

downloader = TwitterDownloader()
test_job = {
    "_id": "1983661036533379486",
    "media_urls": [
        "https://video.twimg.com/amplify_video/1983660987342544896/vid/avc1/896x512/1bOrUdxAdoxiluzy.mp4?tag=21",
    ],
    "text_content": "This is a sample tweet text.",
}
result = downloader.download(test_job)
print(result)