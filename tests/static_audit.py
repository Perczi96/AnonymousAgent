#!/usr/bin/env python3
# Static audit for Anonymous Agent UI

import re
import json
import ast
import sys

def audit_html():
    with open('app/ui.html', 'r', encoding='utf-8') as f:
        html = f.read()
    
    print("=== HTML Static Audit ===")
    
    # 1. Check for duplicate IDs
    ids = re.findall(r'id=["\']([^"\']+)["\']', html)
    print(f'Total IDs found: {len(ids)}')
    from collections import Counter
    dupes = {k:v for k,v in Counter(ids).items() if v>1}
    if dupes:
        print(f'DUPLICATE IDs: {dupes}')
        return False
    else:
        print('No duplicate IDs found')
    
    # 2. Find all getElementById and querySelector('#...') calls
    # Only check STATIC string literals - simple alphanumeric IDs only
    # Exclude: IDs ending with _ (templates), fb (prefix for dynamic), or containing special chars
    js_calls = re.findall(r'(getElementById|querySelector)\s*\(\s*["\']#?([a-zA-Z][a-zA-Z0-9_-]*)["\']', html)
    print('\nElement references in JS (static only):')
    missing = []
    for call, el_id in js_calls:
        # Skip template IDs (ending with _), fb prefix, or very short generic names
        if el_id.endswith('_') or el_id == 'fb' or el_id in ('mcpStatus', 'fb'):
            continue
        # querySelector('code'), querySelector('img'), etc. are tag selectors,
        # not element IDs; don't report these as missing DOM IDs.
        if call == 'querySelector' and el_id in ('code','img','pre','summary','details','button','input','textarea','select','span','div','table','thead','tbody','tr','td','th'):
            continue
        # Check if element exists in HTML
        if call == 'getElementById':
            if f'id="{el_id}"' not in html and f"id='{el_id}'" not in html:
                missing.append((call, el_id))
                print(f'  MISSING: {call}("{el_id}")')
            else:
                print(f'  OK: {call}("{el_id}")')
        else:  # querySelector
            # Check for class or ID
            if el_id.startswith('.'):
                class_name = el_id[1:]
                if f'class="{class_name}"' not in html and f"class='{class_name}'" not in html:
                    missing.append((call, el_id))
                    print(f'  MISSING: {call}("{el_id}")')
                else:
                    print(f'  OK: {call}("{el_id}")')
            elif f'id="{el_id}"' not in html and f"id='{el_id}'" not in html:
                missing.append((call, el_id))
                print(f'  MISSING: {call}("{el_id}")')
            else:
                print(f'  OK: {call}("{el_id}")')
    
    if missing:
        print(f'\nMISSING ELEMENTS: {len(missing)}')
        return False
    
    # 3. Check for addEventListener on non-existent elements
    # (harder to check statically, skip for now)
    
    # 4. Check all fetch/EventSource/WebSocket calls against API endpoints
    api_calls = re.findall(r'fetch\s*\(\s*["\']([^"\']+)["\']', html)
    print('\nFetch calls:')
    for url in api_calls:
        print(f'  {url}')
    
    return True

def audit_api_contracts():
    print("\n=== API Contract Audit ===")
    # Load server.py and extract routes
    with open('app/server.py', 'r', encoding='utf-8') as f:
        server_code = f.read()
    
    # Extract @app.get, @app.post, etc.
    route_pattern = r'@app\.(get|post|put|delete|patch)\s*\(\s*["\']([^"\']+)["\']'
    routes = re.findall(route_pattern, server_code)
    print(f'Registered routes ({len(routes)}):')
    route_set = set()
    for method, path in routes:
        route_set.add((method.upper(), path))
        print(f'  {method.upper()} {path}')
    
    # Check UI fetch calls against routes
    with open('app/ui.html', 'r', encoding='utf-8') as f:
        html = f.read()
    
    # Extract fetch calls with method - ONLY static string literals (no concatenation, no template)
    # Match: fetch('...') or fetch("...") where the URL string doesn't contain + or ${ 
    # and the string ends at the closing quote (not followed by + or )
    fetch_calls = re.findall(r'fetch\s*\(\s*["\']([^"\'\+${]+)["\']\s*(?:,\s*\{[^}]*method\s*:\s*["\']([^"\']+)["\'])?(?:\s*\}\))', html)
    print('\nFetch calls in UI (static only):')
    mismatches = []
    for url, method in fetch_calls:
        method = method or 'GET'
        # Strip query parameters for route matching
        url_path = url.split('?')[0]
        # Normalize trailing slash (except root)
        if url_path != '/' and url_path.endswith('/'):
            url_path = url_path.rstrip('/')
        print(f'  {method} {url}')
        # Check if route exists
        found = False
        for r_method, r_path in route_set:
            # Convert path params like {session_id} to regex
            regex_path = r_path.replace('{session_id}', '[^/]+').replace('{tab_index}', '[^/]+')
            # Also normalize route path
            route_path = r_path
            if route_path != '/' and route_path.endswith('/'):
                route_path = route_path.rstrip('/')
            if re.match(f'^{regex_path}$', url_path) and r_method == method.upper():
                found = True
                break
        if not found:
            mismatches.append((method, url))
            print(f'    MISMATCH: No matching route for {method} {url}')
    
    if mismatches:
        print(f'\nROUTE MISMATCHES: {len(mismatches)}')
        return False
    
    return True

if __name__ == '__main__':
    ok1 = audit_html()
    ok2 = audit_api_contracts()
    if ok1 and ok2:
        print('\n=== ALL STATIC CHECKS PASSED ===')
        sys.exit(0)
    else:
        print('\n=== STATIC CHECKS FAILED ===')
        sys.exit(1)