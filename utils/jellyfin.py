import requests
from loguru import logger
from base64 import b64encode
import json
import concurrent.futures
from .poster_generation import fetch_collection_posters, safe_download, create_mosaic, get_font


class JellyfinClient:

    imdb_to_jellyfin_type_map = {
        "movie": ["Movie"],
        "short": ["Movie"],
        "tvEpisode": ["TvProgram", "Episode"],
        "tvSeries": ["Program", "Series"],
        "tvShort": ["TvProgram", "Episode", "Program"],
        "tvMiniSeries": ["Program", "Series"],
        "tvMovie": ["Movie", "TvProgram", "Episode"],
        "video": ["Movie", "TvProgram", "Episode", "Series"],
        "show": ["Program", "Series"],
    }

    def __init__(self, server_url: str, api_key: str, user_id: str):
        self.server_url = server_url
        self.api_key = api_key
        self.user_id = user_id

        # Cache for storing complete media type lists
        self.media_cache = {}

        # Check if server is reachable
        try:
            requests.get(self.server_url)
        except requests.exceptions.ConnectionError:
            raise Exception("Server is not reachable")

        # Check if api key is valid
        res = requests.get(f"{self.server_url}/System/Info", headers={"X-Emby-Token": self.api_key})
        if res.status_code != 200:
            raise Exception("Invalid API key")

        jf_info = res.json()
        logger.debug(f"Jellyfin Version: {jf_info['Version']}")

        # Check if user id is valid
        res = requests.get(f"{self.server_url}/Users/{self.user_id}", headers={"X-Emby-Token": self.api_key})
        if res.status_code != 200:
            raise Exception("Invalid user id")


    def get_all_collections(self):
        params = {
            "enableTotalRecordCount": "false",
            "enableImages": "false",
            "Recursive": "true",
            "includeItemTypes": "BoxSet",
            "fields": ["Name", "Id", "Tags"]
        }
        logger.info("Getting collections list...")
        res = requests.get(f'{self.server_url}/Users/{self.user_id}/Items',headers={"X-Emby-Token": self.api_key}, params=params)
        return res.json()["Items"]


    def find_collection_with_name_or_create(self, list_name: str, list_id: str, description: str, plugin_name: str) -> str:
        '''Returns the collection id of the collection with the given name. If it doesn't exist, it creates a new collection and returns the id of the new collection.'''
        collection_id = None
        collections = self.get_all_collections()

        # Check if list name in tags
        for collection in collections:
            if json.dumps(list_id) in collection["Tags"]:
                collection_id = collection["Id"]
                break

        # if no match - Check if list name == collection name
        if collection_id is None:
            for collection in collections:
                if list_name == collection["Name"]:
                    collection_id = collection["Id"]
                    break

        if collection_id is not None:
            logger.info("found existing collection: " + list_name + " (" + collection_id + ")")

        if collection_id is None:
            # Collection doesn't exist -> Make a new one
            logger.info("No matching collection found for: " + list_name + ". Creating new collection...")
            res2 = requests.post(f'{self.server_url}/Collections',headers={"X-Emby-Token": self.api_key}, params={"name": list_name})
            collection_id = res2.json()["Id"]

        # Update collection description and add tags to we can find it later
        if collection_id is not None:
            collection = requests.get(f'{self.server_url}/Users/{self.user_id}/Items/{collection_id}', headers={"X-Emby-Token": self.api_key}).json()
            if collection.get("Overview", "") == "" and description is not None:
                collection["Overview"] = description
            collection["Tags"] = list(set(collection.get("Tags", []) + ["Jellyfin-Auto-Collections", plugin_name, json.dumps(list_id)]))
            r = requests.post(f'{self.server_url}/Items/{collection_id}',headers={"X-Emby-Token": self.api_key}, json=collection)

        return collection_id

    def has_poster(self, collection_id):
        '''Check if a collection already has a poster'''
        poster_url = f"{self.server_url}/Items/{collection_id}/Images/Primary"
        r = requests.get(poster_url, headers={"X-Emby-Token": self.api_key})
        if r.status_code == 404:
            return False
        return True


    def make_poster(self, collection_id, collection_name, mosaic_limit=20, google_font_url="https://fonts.googleapis.com/css2?family=Dosis:wght@800&display=swap"):

        # Check if collection poster exists
        poster_urls = fetch_collection_posters(self.server_url, self.api_key, self.user_id, collection_id)[:mosaic_limit]
        headers={"X-Emby-Token": self.api_key}

        # Use a ThreadPoolExecutor to download images in parallel
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
            futures = [executor.submit(safe_download, url, headers) for url in poster_urls]
            results = [future.result() for future in concurrent.futures.as_completed(futures)]

        # Filter out any failed downloads (None values)
        poster_images = [img for img in results if img is not None]

        font_path = get_font(google_font_url)

        if poster_images:
            safe_name = collection_name.replace(" ", "_").replace("/", "_")
            output_path = f"/tmp/{safe_name}_cover.jpg"
            create_mosaic(poster_images, collection_name, output_path, font_path)
        else:
            logger.warning(f"No posters available for collection '{collection_name}'. Skipping mosaic generation.")
            return

        # Upload

        from PIL import Image
        img = Image.open(output_path)  # or whatever format
        img = img.convert("RGB")  # Ensures it's safe for JPEG
        img.save(output_path, format="JPEG")

        with open(output_path, 'rb') as f:
            img_data = f.read()
        encoded_data = b64encode(img_data)

        headers["Content-Type"] = "image/jpeg"
        r = requests.post(f"{self.server_url}/Items/{collection_id}/Images/Primary", headers=headers, data=encoded_data)


    def add_item_to_collection(self, collection_id: str, item, year_filter: bool = True, jellyfin_query_parameters={}):
        '''Adds an item to a collection based on item name and release year'''

        # Convert media type using the mapping
        media_types = item["media_type"]
        if isinstance(media_types, str):
            media_types = self.imdb_to_jellyfin_type_map.get(media_types, [media_types])
        elif not isinstance(media_types, list):
            media_types = [media_types]

        # Get cached media list for this type, or fetch and cache it
        media_list = self._get_cached_media_list(media_types, jellyfin_query_parameters)

        # Log the size of the media list for debugging
        logger.debug(f"Media list size for types {media_types}: {len(media_list)} items")

        # Check if there's an exact imdb_id match first
        matches = []
        if "imdb_id" in item:
            for result in media_list:
                if result["ProviderIds"].get("Imdb", None) == item["imdb_id"]:
                    matches.append(result)

        logger.debug(f"Found {len(matches)} items matching IMDB ID {item.get('imdb_id', 'N/A')} for {item['title']}")

        # If multiple matches found by IMDB ID, disambiguate with year
        if len(matches) > 1:
            if year_filter and "release_year" in item:
                # Filter by year
                year_matches = [match for match in matches if str(match.get("ProductionYear", None)) == str(item["release_year"])]
                if len(year_matches) > 0:
                    matches = year_matches
            # If still multiple matches or year filter disabled, just take the first one
            match = matches[0] if matches else None
        elif len(matches) == 1:
            match = matches[0]
        else:
            # No IMDB ID match found, try to match by title as a fallback
            match = None
            for result in media_list:
                if result.get("Name", "").lower().strip() == item["title"].lower().strip():
                    if not year_filter or str(result.get("ProductionYear", None)) == str(item.get("release_year")):
                        match = result
                        break

            # Add extra logging to help troubleshoot
            if match is None:
                # Log all media items for debugging
                logger.debug(f"Titles in Jellyfin for {item['title']}: {[result.get('Name', '') + ' (' + str(result.get('ProductionYear', 'N/A')) + ')' for result in media_list[:5]]}") # log first 5 items
                logger.debug(f"Looking for: '{item['title']}' with year '{item.get('release_year')}'")

        if match is None:
            logger.warning(f"Item {item['title']} ({item.get('release_year','N/A')}) {item.get('imdb_id','')} not found in jellyfin")
            logger.debug(f"List Candidate: {item}")
            logger.debug(f"JF Search: {media_list if media_list else 'No items in media list'}")
            return False
        else:
            try:
                item_id = match["Id"]
                requests.post(f'{self.server_url}/Collections/{collection_id}/Items?ids={item_id}',headers={"X-Emby-Token": self.api_key})
                logger.info(f"Added {item['title']} to collection")
                logger.debug(f"\tList item: {item}")
                logger.debug(f"\tMatched JF item: {match}")
                return True
            except json.decoder.JSONDecodeError:
                logger.error(f"Error adding {item['title']} to collection - JSONDecodeError")
        return False



    def add_item_to_collection_by_id(self, collection_id: str, item_jellyfin_id: str, title: str = None):
        '''Adds an item to a collection directly by Jellyfin item ID'''
        try:
            requests.post(f'{self.server_url}/Collections/{collection_id}/Items?ids={item_jellyfin_id}',
                         headers={"X-Emby-Token": self.api_key})
            item_name = f"{title} (ID:{item_jellyfin_id})" if title else f"ID:{item_jellyfin_id}"
            logger.info(f"Added item {item_name} to collection {collection_id}")
            return True
        except Exception as e:
            logger.error(f"Error adding item {item_name} to collection - {str(e)}")
            return False


    def clear_collection(self, collection_id: str):
        '''Clears a collection by removing all items from it'''
        res = requests.get(f'{self.server_url}/Users/{self.user_id}/Items',headers={"X-Emby-Token": self.api_key}, params={"Recursive": "true", "parentId": collection_id})
        all_ids = [item["Id"] for item in res.json()["Items"]]

        # chunk ids into groups of 10
        all_ids = [all_ids[i:i + 10] for i in range(0, len(all_ids), 10)]
        for ids in all_ids:
             requests.delete(f'{self.server_url}/Collections/{collection_id}/Items',headers={"X-Emby-Token": self.api_key}, params={"ids": ",".join(ids)})

        logger.info(f"Cleared collection {collection_id}")

    def _get_cached_media_list(self, media_types, jellyfin_query_parameters={}):
        '''Get cached list of media items for specific types, or fetch from Jellyfin if not cached'''
        # Create a combined cache key for the specific combination of media types and query parameters for the final result
        combined_cache_key = (tuple(media_types), tuple(sorted(jellyfin_query_parameters.items())))

        # If we already have this combination cached, return it
        if combined_cache_key in self.media_cache:
            return self.media_cache[combined_cache_key]

        # Otherwise, fetch each media type separately and combine
        all_items = []

        for media_type in media_types:
            # Create a cache key for each individual media type with the same query parameters
            single_type_cache_key = (media_type, tuple(sorted(jellyfin_query_parameters.items())))

            # Check if this media type is already cached
            if single_type_cache_key not in self.media_cache:
                # Fetch all items of this specific media type from Jellyfin (with and without IMDB IDs)
                params = {
                    "enableTotalRecordCount": "false",
                    "enableImages": "false",
                    "Recursive": "true",
                    "IncludeItemTypes": media_type,
                    "fields": ["ProviderIds", "ProductionYear", "Name"]
                }

                params = {**params, **jellyfin_query_parameters}

                res = requests.get(f'{self.server_url}/Users/{self.user_id}/Items',
                                  headers={"X-Emby-Token": self.api_key}, params=params)

                self.media_cache[single_type_cache_key] = res.json()["Items"]
                logger.info(f"Fetched and cached {len(self.media_cache[single_type_cache_key])} items for media type: {media_type}")

            # Add the items of this type to our combined list
            all_items.extend(self.media_cache[single_type_cache_key])

        # Cache the combined result to avoid recomputation
        self.media_cache[combined_cache_key] = all_items
        logger.info(f"Combined {len(all_items)} items from media types: {media_types}")

        return self.media_cache[combined_cache_key]
