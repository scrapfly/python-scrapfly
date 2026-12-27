"""
WARC Parsing Utilities

This module provides utilities for parsing WARC (Web ARChive) format files.
WARC is a standard format for storing web crawl data.

The module provides automatic gzip decompression, record iteration, and
high-level interfaces for extracting page data.
"""

import gzip
import re
from typing import Iterator, List, Dict, Optional, BinaryIO, Union
from dataclasses import dataclass
from io import BytesIO
from urllib.parse import urlsplit


@dataclass
class WarcRecord:
    """
    Represents a single WARC record

    A WARC file contains multiple records, each representing a captured
    HTTP transaction or metadata.
    """
    record_type: str  # Type of record (response, request, metadata, etc.)
    url: str  # Associated URL
    headers: Dict[str, str]  # HTTP headers
    content: bytes  # Response body/content
    status_code: Optional[int]  # HTTP status code (for response records)
    warc_headers: Dict[str, str]  # WARC-specific headers

    @property
    def duration(self) -> Optional[float]:
        """The duration of the scrape in seconds"""
        duration = (self.warc_headers or {}).get('WARC-Scrape-Duration')

        return float(duration) if duration else None

    @property
    def log_id(self) -> Optional[str]:
        """The log ID of the scrape"""
        return (self.warc_headers or {}).get('WARC-Scrape-Log-Id')

    @property
    def country(self) -> Optional[str]:
        """The proxy country of the scrape"""
        return (self.warc_headers or {}).get('WARC-Scrape-Country')

    @property
    def is_empty_redirect(self) -> bool:
        """Whether the record is a redirect without a body"""
        return 300 <= (self.status_code or 0) < 400 and not self.content

    @property
    def requested_url(self) -> str:
        """The URL the crawl asked for, another one than url behind a redirect"""
        return self.warc_headers.get('WARC-Refers-To-Target-URI') or self.url

    def __repr__(self):
        return f"WarcRecord(type={self.record_type}, url={self.url}, status={self.status_code})"


class WarcParser:
    """
    Parser for WARC files with automatic decompression

    Provides methods to iterate through WARC records and extract page data.

    Example:
        ```python
        # From bytes
        parser = WarcParser(warc_bytes)

        # Iterate all records
        for record in parser.iter_records():
            print(f"{record.url}: {record.status_code}")

        # Get only HTTP responses
        for record in parser.iter_responses():
            print(f"Page: {record.url}")
            html = record.content.decode('utf-8')

        # Get all pages as simple dicts
        pages = parser.get_pages()
        for page in pages:
            print(f"{page['url']}: {page['status_code']}")
        ```
    """

    def __init__(self, warc_data: Union[bytes, BinaryIO]):
        """
        Initialize WARC parser

        Args:
            warc_data: WARC data as bytes or file-like object
                      (supports both gzip-compressed and uncompressed)
        """
        if isinstance(warc_data, bytes):
            # Try to decompress if gzipped
            if warc_data[:2] == b'\x1f\x8b':  # gzip magic number
                try:
                    warc_data = gzip.decompress(warc_data)
                except Exception:
                    pass  # Not gzipped or decompression failed
            self._data = BytesIO(warc_data)
        else:
            magic = warc_data.read(2)
            warc_data.seek(0)
            if magic == b'\x1f\x8b':
                warc_data = gzip.GzipFile(fileobj=warc_data)
            self._data = warc_data

    def iter_records(self) -> Iterator[WarcRecord]:
        """
        Iterate through all WARC records

        Yields:
            WarcRecord: Each record in the WARC file
        """
        position = 0

        while True:
            # Each iteration has its own position
            self._data.seek(position)

            # Read WARC version line
            version_line = self._read_line()
            if not version_line or not version_line.startswith(b'WARC/'):
                break

            # Read WARC headers
            warc_headers = self._read_headers()
            if not warc_headers:
                break

            # Get content length
            content_length = int(warc_headers.get('Content-Length', 0))

            # Read content block
            content_block = self._data.read(content_length)

            # Skip trailing newlines
            self._read_line()
            self._read_line()
            position = self._data.tell()

            # Parse the record
            record = self._parse_record(warc_headers, content_block)
            if record:
                yield record

    def iter_responses(self) -> Iterator[WarcRecord]:
        """
        Iterate through HTTP response records only

        Filters out non-response records (requests, metadata, etc.)

        Yields:
            WarcRecord: HTTP response records only
        """
        for record in self.iter_records():
            if record.record_type == 'response' and record.status_code:
                yield record

    def iter_pages(self) -> Iterator[WarcRecord]:
        """
        Iterate through the pages of the crawl

        Each requested URL comes once, with its newest response: a redirect only
        when the page it leads to has no record. The site's robots.txt is left out.
        The WARC is read to its end before the first page is given.

        Yields:
            WarcRecord: The response record of each page
        """
        kept = {}
        answered = set()

        for index, record in enumerate(self.iter_responses()):
            url = record.requested_url

            if urlsplit(url).path == '/robots.txt':
                continue

            if record.is_empty_redirect:
                if url in answered:
                    continue
            else:
                answered.add(url)

            kept[url] = index

        indexes = set(kept.values())

        for index, record in enumerate(self.iter_responses()):
            if index in indexes:
                yield record

    def find_page(self, url: str) -> Optional[WarcRecord]:
        """
        Find the newest response to a URL

        Args:
            url: The URL the crawl requested, or else a URL that answered

        Returns:
            WarcRecord: For a requested URL, its page, or its redirect when the page
            it leads to has no record. For a URL that only answered, its newest page, or its
            newest redirect when it gave no page. None if the crawl has no response for it
        """
        page = None
        redirect = None
        answer = None

        for record in self.iter_responses():
            if record.requested_url == url:
                if record.is_empty_redirect:
                    redirect = record
                else:
                    page = record

            if record.url == url:
                if answer is None or answer.is_empty_redirect or not record.is_empty_redirect:
                    answer = record

        return page or redirect or answer

    def get_pages(self) -> List[Dict]:
        """
        Get all crawled pages as simple dictionaries

        This is the easiest way to access crawl results without dealing
        with WARC format details.

        Returns:
            List of dicts with keys: url, status_code, headers, content

        Example:
            ```python
            pages = parser.get_pages()
            for page in pages:
                print(f"{page['url']}: {len(page['content'])} bytes")
                html = page['content'].decode('utf-8')
            ```
        """
        pages = []
        for record in self.iter_responses():
            pages.append({
                'url': record.url,
                'status_code': record.status_code,
                'headers': record.headers,
                'content': record.content
            })
        return pages

    def _read_line(self) -> bytes:
        """Read a single line from the WARC file"""
        line = self._data.readline()
        return line.rstrip(b'\r\n')

    def _read_headers(self) -> Dict[str, str]:
        """Read headers until empty line"""
        headers = {}
        while True:
            line = self._read_line()
            if not line:
                break

            # Parse header line
            if b':' in line:
                key, value = line.split(b':', 1)
                headers[key.decode('utf-8').strip()] = value.decode('utf-8').strip()

        return headers

    def _parse_record(self, warc_headers: Dict[str, str], content_block: bytes) -> Optional[WarcRecord]:
        """Parse a WARC record from headers and content"""
        record_type = warc_headers.get('WARC-Type', '')
        url = warc_headers.get('WARC-Target-URI', '')

        if record_type == 'response':
            # Parse HTTP response
            http_headers, body = self._parse_http_response(content_block)
            status_code = self._extract_status_code(content_block)

            return WarcRecord(
                record_type=record_type,
                url=url,
                headers=http_headers,
                content=body,
                status_code=status_code,
                warc_headers=warc_headers
            )
        elif record_type in ['request', 'metadata', 'warcinfo']:
            # Other record types - store raw content
            return WarcRecord(
                record_type=record_type,
                url=url,
                headers={},
                content=content_block,
                status_code=None,
                warc_headers=warc_headers
            )

        return None

    def _parse_http_response(self, content_block: bytes) -> tuple:
        """Parse HTTP response into headers and body"""
        try:
            # Split on double newline (end of headers)
            parts = content_block.split(b'\r\n\r\n', 1)
            if len(parts) < 2:
                parts = content_block.split(b'\n\n', 1)

            if len(parts) == 2:
                header_section, body = parts
            else:
                header_section, body = content_block, b''

            # Parse headers
            headers = {}
            lines = header_section.split(b'\r\n') if b'\r\n' in header_section else header_section.split(b'\n')

            # Skip status line
            for line in lines[1:]:
                if b':' in line:
                    key, value = line.split(b':', 1)
                    headers[key.decode('utf-8', errors='ignore').strip()] = value.decode('utf-8', errors='ignore').strip()

            return headers, body

        except Exception:
            return {}, content_block

    def _extract_status_code(self, content_block: bytes) -> Optional[int]:
        """Extract HTTP status code from response"""
        try:
            # Look for HTTP status line (e.g., "HTTP/1.1 200 OK" or "HTTP/2 200")
            first_line = content_block.split(b'\r\n', 1)[0] if b'\r\n' in content_block else content_block.split(b'\n', 1)[0]
            match = re.match(rb'HTTP/\d(?:\.\d)? (\d+)', first_line)
            if match:
                return int(match.group(1))
        except Exception:
            pass
        return None


def parse_warc(warc_data: Union[bytes, BinaryIO]) -> WarcParser:
    """
    Convenience function to create a WARC parser

    Args:
        warc_data: WARC data as bytes or file-like object

    Returns:
        WarcParser: Parser instance

    Example:
        ```python
        from scrapfly import parse_warc

        # Quick way to get all pages
        pages = parse_warc(warc_bytes).get_pages()
        for page in pages:
            print(f"{page['url']}: {page['status_code']}")
        ```
    """
    return WarcParser(warc_data)
