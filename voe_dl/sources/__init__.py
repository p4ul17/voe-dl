from . import (
    method1_var_sources,
    method2_script_patterns,
    method3_video_tags,
    method4_regex_urls,
    method5_base64_blobs,
    method6_a168c,
    method7_mkgma,
    method8_obfuscated_json,
)

SOURCE_METHODS = [
    # Current player pages also contain decoy media URLs in unrelated scripts.
    method8_obfuscated_json.find_sources,
    method1_var_sources.find_sources,
    method2_script_patterns.find_sources,
    method3_video_tags.find_sources,
    method4_regex_urls.find_sources,
    method5_base64_blobs.find_sources,
    method6_a168c.find_sources,
    method7_mkgma.find_sources,
]
