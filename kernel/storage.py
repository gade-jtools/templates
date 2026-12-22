"""File storage: one bucket, one prefix per tenant. Amazon S3 in AWS, S3Mock locally."""
from functools import lru_cache

import boto3

from .config import settings


@lru_cache(maxsize=1)
def s3():
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
    )
