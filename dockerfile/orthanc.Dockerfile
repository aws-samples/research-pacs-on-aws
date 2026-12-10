# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

# The orthancteam/orthanc image already ships the AWS S3 storage plugin
# (/usr/share/orthanc/plugins-available/libOrthancAwsS3Storage.so). orthanc_s3.py
# enables it at startup when the RPACS_S3_DICOM_* environment variables are set.
ARG ORTHANC_VERSION=24.5.1
FROM orthancteam/orthanc:$ORTHANC_VERSION
RUN pip3 install boto3 --break-system-packages
COPY orthanc_s3.py /orthanc_s3.py
RUN chmod +x /orthanc_s3.py
ENV BEFORE_ORTHANC_STARTUP_SCRIPT=/orthanc_s3.py
