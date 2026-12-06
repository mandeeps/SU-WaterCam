#!/bin/sh
# depending on your OS version you may need libcamera-still
# Keep --immediate: without it rpicam-still's auto exposure washes the photo
# out on some units (#357).
# Full sensor size, the size the capture workflow and the camera calibration use.
rpicam-still --immediate --nopreview --width 2592 --height 1944 -o "$(date +"%Y_%m_%d_%I_%M_%S_%p").jpg"
