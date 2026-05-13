"""
Groq API Key Health Check Test

Run with: pytest tests/unit/extraction/test_groq_api_keys.py -v
Or directly: python tests/unit/extraction/test_groq_api_keys.py
"""
import asyncio
import time
import sys
import os

# Add project root to path so direct execution works.
THIS_DIR = os.path.abspath(os.path.dirname(__file__))
PROJECT_ROOT = THIS_DIR
while True:
    if os.path.isfile(os.path.join(PROJECT_ROOT, "src", "config.py")):
        break
    parent = os.path.dirname(PROJECT_ROOT)
    if parent == PROJECT_ROOT:
        raise RuntimeError(
            f"Could not find project root from {THIS_DIR}; expected src/config.py"
        )
    PROJECT_ROOT = parent

if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.config import Config, logger


# Keep the request tiny to validate API key health only.
TEST_PROMPT = "Reply with exactly: OK"


async def test_single_key(client, key_mask: str) -> dict:
    """Test a single Groq key."""
    start_time = time.time()
    try:
        response = await client.chat.completions.create(
            messages=[
                {"role": "system", "content": "Reply briefly and exactly as instructed."},
                {"role": "user", "content": TEST_PROMPT}
            ],
            model="llama-3.1-8b-instant",
            temperature=0,
            max_tokens=8,
        )

        duration_ms = (time.time() - start_time) * 1000

        # Check response
        content = response.choices[0].message.content
        usage = response.usage if response.usage else None

        result = {
            "key_mask": key_mask,
            "success": True,
            "duration_ms": round(duration_ms, 2),
            "input_tokens": usage.prompt_tokens if usage else 0,
            "output_tokens": usage.completion_tokens if usage else 0,
            "total_tokens": usage.total_tokens if usage else 0,
            "response_id": getattr(response, "id", None),
            "response_model": getattr(response, "model", None),
            "created_unix": getattr(response, "created", None),
            "finish_reason": response.choices[0].finish_reason if response.choices else None,
            "response_preview": content[:80] if content else "Empty"
        }
        return result

    except Exception as e:
        duration_ms = (time.time() - start_time) * 1000
        return {
            "key_mask": key_mask,
            "success": False,
            "duration_ms": round(duration_ms, 2),
            "error": str(e)[:200]
        }


async def test_groq_keys_parallel(keys: list, num_tests: int = 3) -> list:
    """Test all keys in parallel to check for rate limit conflicts."""
    from openai import AsyncOpenAI

    results = []

    # Test each key multiple times
    for key_idx, key in enumerate(keys):
        key_mask = f"Key-{key_idx + 1}...{key[-4:]}" if len(key) > 4 else f"Key-{key_idx + 1}"
        client = AsyncOpenAI(api_key=key, base_url="https://api.groq.com/openai/v1")

        print(f"\n{'='*50}")
        print(f"Testing {key_mask}")
        print(f"{'='*50}")

        key_results = []
        for i in range(num_tests):
            result = await test_single_key(client, key_mask)
            key_results.append(result)

            status = "✓" if result["success"] else "✗"
            print(f"  Test {i+1}: {status} - {result['duration_ms']}ms")

            if result["success"]:
                print(f"    Tokens: {result.get('input_tokens', 0)} in / {result.get('output_tokens', 0)} out / {result.get('total_tokens', 0)} total")
                print(f"    Response: id={result.get('response_id')} model={result.get('response_model')} finish_reason={result.get('finish_reason')} created={result.get('created_unix')}")
                print(f"    Preview: {result.get('response_preview')}")
            else:
                print(f"    Error: {result.get('error', 'Unknown')[:100]}")

            # Small delay between tests for same key
            if i < num_tests - 1:
                await asyncio.sleep(1)

        # Summary for this key
        successful = sum(1 for r in key_results if r["success"])
        avg_duration = sum(r["duration_ms"] for r in key_results) / len(key_results)

        print(f"\n  Summary: {successful}/{num_tests} successful, avg {avg_duration:.0f}ms")

        results.append({
            "key_index": key_idx,
            "key_mask": key_mask,
            "tests": key_results,
            "success_rate": successful / num_tests,
            "avg_duration_ms": round(avg_duration, 2)
        })

        await client.close()

        # Delay between keys to avoid rate limiting
        await asyncio.sleep(2)

    return results


async def test_all_keys_concurrent():
    """Test all keys simultaneously to see if they interfere."""
    print("\n" + "="*60)
    print("CONCURRENT TEST - All keys at once")
    print("="*60)

    from openai import AsyncOpenAI

    keys = Config.GROQ_API_KEYS
    if not keys:
        print("No Groq API keys configured!")
        return

    print(f"Testing {len(keys)} keys concurrently...")

    # Create all clients
    clients = []
    for i, key in enumerate(keys):
        client = AsyncOpenAI(
            api_key=key,
            base_url="https://api.groq.com/openai/v1",
            max_retries=0  # No retries - we want to see the error
        )
        clients.append((f"Key-{i+1}...{key[-4:]}", client))

    # Fire all requests at once
    tasks = [
        test_single_key(client, mask)
        for mask, client in clients
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Print results
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            print(f"  {clients[i][0]}: ✗ Exception - {str(result)[:100]}")
        else:
            status = "✓" if result["success"] else "✗"
            print(f"  {clients[i][0]}: {status} - {result['duration_ms']}ms")

    # Cleanup
    for _, client in clients:
        await client.close()


async def main():
    print("="*60)
    print("GROQ API KEY HEALTH CHECK")
    print("="*60)

    keys = Config.GROQ_API_KEYS
    if not keys:
        print("\nERROR: No Groq API keys found!")
        print("Set GROQ_API_KEYS (or GROQ_API_KEY_DEV in dev mode) in your .env")
        return

    print(f"\nFound {len(keys)} Groq API keys configured")

    # Test 1: Sequential tests with delays
    print("\n" + "="*60)
    print("SEQUENTIAL TESTS - Testing each key individually")
    print("="*60)

    results = await test_groq_keys_parallel(keys, num_tests=2)

    # Summary
    print("\n" + "="*60)
    print("FINAL SUMMARY")
    print("="*60)

    total_tests = len(results) * 2
    total_passed = sum(1 for r in results if r["success_rate"] > 0)

    print(f"\nKeys tested: {len(results)}")
    print(f"Success rate: {total_passed}/{len(results)} keys working")

    for r in results:
        status = "✓ WORKING" if r["success_rate"] > 0 else "✗ FAILED"
        print(f"  {r['key_mask']}: {status} ({r['avg_duration_ms']}ms avg)")

    # Test 2: Concurrent test
    await test_all_keys_concurrent()

    print("\n" + "="*60)
    print("HEALTH CHECK COMPLETE")
    print("="*60)


if __name__ == "__main__":
    asyncio.run(main())
