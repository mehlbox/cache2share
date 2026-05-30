#!/bin/bash

###############################################################################
# Load Configuration from json
###############################################################################

# Require the config‑file path as the first argument:
CONFIG_FILE="$1"

if [[ -z "$CONFIG_FILE" ]]; then
  echo "[ERROR] No path to config file given"
  exit 1
fi

# Ensure the file actually exists:
if [[ ! -f "$CONFIG_FILE" ]]; then
  echo "[ERROR] Config file '$CONFIG_FILE' not found."
  exit 1
fi

# Ensure jq is installed before proceeding.
if ! command -v jq >/dev/null 2>&1; then
    echo "[ERROR] 'jq' is not installed. Please install jq and try again."
    exit 1
fi

# Ensure an NFS mount helper is available before doing any work.
if ! command -v mount.nfs >/dev/null 2>&1 && \
   ! command -v mount.nfs4 >/dev/null 2>&1 && \
   [ ! -x /sbin/mount.nfs ] && [ ! -x /usr/sbin/mount.nfs ]; then
    echo "[ERROR] NFS client utilities are missing (mount.nfs/mount.nfs4 not found)."
    echo "[ERROR] Install the 'nfs-common' package on this host and re-run the script."
    exit 1
fi

# extract the server names at the top level:
SERVERS=($(jq -r 'keys[]' "$CONFIG_FILE"))

MOUNT_CHECK_TIMEOUT=8
MOUNT_COMMAND_TIMEOUT=30
UMOUNT_TIMEOUT=15
SSH_CONNECT_TIMEOUT=30

###############################################################################
# Function Definitions
###############################################################################
# Check if the SSH tunnel on a given local port is active
is_tunnel_active() {
    local port=$1
    timeout 1 bash -c "</dev/tcp/localhost/${port}" &>/dev/null
}

# Start the SSH tunnel used by the local NFS mount.
start_ssh_tunnel() {
    local local_port=$1
    local remote_nfs_port=$2
    local ssh_server_port=$3
    local ssh_user=$4
    local ssh_server=$5
    local ssh_output

    if ! ssh_output=$(timeout "${SSH_CONNECT_TIMEOUT}" ssh -f -N -L "${local_port}:localhost:${remote_nfs_port}" \
        -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=10 \
        -o ServerAliveCountMax=3 \
        -o ConnectTimeout=10 \
        -p "${ssh_server_port}" \
        "${ssh_user}@${ssh_server}" 2>&1); then
        echo "[ERROR] Failed to start SSH tunnel on local port ${local_port}: ${ssh_output}"
        return 1
    fi
}

# Stop whatever process is listening on the configured tunnel port.
stop_ssh_tunnel() {
    local port=$1
    local pids

    if command -v lsof >/dev/null 2>&1; then
        pids=$(lsof -nP -tiTCP:"${port}" -sTCP:LISTEN 2>/dev/null || true)
    elif command -v ss >/dev/null 2>&1; then
        pids=$(ss -H -ltnp "sport = :${port}" 2>/dev/null | sed -n 's/.*pid=\([0-9]\+\).*/\1/p' | sort -u)
    elif command -v fuser >/dev/null 2>&1; then
        pids=$(fuser -n tcp "${port}" 2>/dev/null || true)
    else
        echo "[WARNING] Cannot find lsof, ss, or fuser; unable to stop tunnel on port ${port}."
        return 1
    fi

    if [[ -z "${pids}" ]]; then
        echo "[INFO] No listener found on local port ${port}."
        return 0
    fi

    echo "[INFO] Stopping stale tunnel listener(s) on local port ${port}: ${pids}"
    while read -r pid; do
        [[ -n "${pid}" ]] && sudo kill "${pid}" 2>/dev/null || true
    done <<< "${pids}"

    sleep 1
    if is_tunnel_active "${port}"; then
        echo "[WARNING] Tunnel listener on port ${port} survived SIGTERM; sending SIGKILL."
        while read -r pid; do
            [[ -n "${pid}" ]] && sudo kill -KILL "${pid}" 2>/dev/null || true
        done <<< "${pids}"
        sleep 1
    fi
}

# Check if the given mount point is currently mounted
is_nfs_mounted() {
    local mount_point=$1
    local fstype
    fstype=$(findmnt -rn -M "${mount_point}" -o FSTYPE 2>/dev/null)
    [[ "${fstype}" == nfs* ]]
}

# Return the NFS port recorded by the kernel for an existing mount.
nfs_mount_port() {
    local mount_point=$1
    local options
    options=$(findmnt -rn -M "${mount_point}" -o OPTIONS 2>/dev/null) || return 1
    tr ',' '\n' <<< "${options}" | sed -n 's/^port=//p' | head -n 1
}

# Check if the mount point directory is accessible (i.e. can be listed)
is_mount_accessible() {
    local mount_point=$1
    timeout "${MOUNT_CHECK_TIMEOUT}" ls -1 "${mount_point}" >/dev/null 2>&1
}

# Detach a stale NFS mount. Normal unmount is preferred; force/lazy are recovery
# fallbacks for stale or busy NFS clients.
unmount_nfs_share() {
    local mount_point=$1
    local umount_output

    if ! is_nfs_mounted "${mount_point}"; then
        echo "[INFO] ${mount_point} is no longer an active NFS mount."
        return 0
    fi

    if umount_output=$(timeout "${UMOUNT_TIMEOUT}" sudo umount "${mount_point}" 2>&1); then
        echo "[SUCCESS] Unmounted ${mount_point}."
        return 0
    fi
    if ! is_nfs_mounted "${mount_point}"; then
        echo "[SUCCESS] ${mount_point} is no longer mounted after normal unmount attempt."
        return 0
    fi
    echo "[WARNING] Normal unmount failed for ${mount_point}: ${umount_output}"

    if umount_output=$(timeout "${UMOUNT_TIMEOUT}" sudo umount -f "${mount_point}" 2>&1); then
        echo "[SUCCESS] Force-unmounted ${mount_point}."
        return 0
    fi
    if ! is_nfs_mounted "${mount_point}"; then
        echo "[SUCCESS] ${mount_point} is no longer mounted after force unmount attempt."
        return 0
    fi
    echo "[WARNING] Force unmount failed for ${mount_point}: ${umount_output}"

    if umount_output=$(timeout "${UMOUNT_TIMEOUT}" sudo umount -l "${mount_point}" 2>&1); then
        echo "[SUCCESS] Lazy-unmounted ${mount_point}."
        return 0
    fi
    if ! is_nfs_mounted "${mount_point}"; then
        echo "[SUCCESS] ${mount_point} is no longer mounted after lazy unmount attempt."
        return 0
    fi

    echo "[ERROR] Lazy unmount failed for ${mount_point}: ${umount_output}"
    return 1
}

# Run the NFS mount command and verify it really succeeded.
mount_nfs_share() {
    local mount_point=$1
    local nfs_share=$2
    local local_port=$3
    local mount_opts="ro,port=${local_port},nolock,soft,timeo=5,retrans=3"
    local mount_output

    if ! mount_output=$(timeout "${MOUNT_COMMAND_TIMEOUT}" sudo mount -t nfs -o "${mount_opts}" 127.0.0.1:"${nfs_share}" "${mount_point}" 2>&1); then
        echo "[ERROR] Failed to mount ${nfs_share} at ${mount_point}: ${mount_output}"
        return 1
    fi

    if ! is_nfs_mounted "${mount_point}"; then
        echo "[ERROR] Mount command returned success but ${mount_point} is not an active NFS mount."
        echo "[DEBUG] Mount output: ${mount_output}"
        return 1
    fi

    if ! is_mount_accessible "${mount_point}"; then
        echo "[ERROR] ${mount_point} is mounted but not accessible (check tunnel/NFS server)."
        return 1
    fi

    echo "[SUCCESS] NFS share mounted successfully at ${mount_point}."
}

# Full recovery path for an NFS mount that exists but returns errors/timeouts.
recover_nfs_mount() {
    local mount_point=$1
    local nfs_share=$2
    local local_port=$3
    local remote_nfs_port=$4
    local ssh_server_port=$5
    local ssh_user=$6
    local ssh_server=$7
    local active_mount_port

    echo "[WARNING] Mount point ${mount_point} is not accessible. Rebuilding mount and tunnel..."
    active_mount_port=$(nfs_mount_port "${mount_point}" || true)

    if ! unmount_nfs_share "${mount_point}"; then
        echo "[ERROR] Could not detach stale mount ${mount_point}; skipping remount."
        return 1
    fi

    if [[ -n "${active_mount_port}" && "${active_mount_port}" != "${local_port}" ]]; then
        echo "[INFO] Existing mount used local port ${active_mount_port}; stopping that tunnel too."
        stop_ssh_tunnel "${active_mount_port}" || true
    fi
    stop_ssh_tunnel "${local_port}" || true

    echo "[INFO] Re-establishing SSH tunnel on local port ${local_port}..."
    if ! start_ssh_tunnel "${local_port}" "${remote_nfs_port}" "${ssh_server_port}" "${ssh_user}" "${ssh_server}"; then
        return 1
    fi

    if ! is_tunnel_active "${local_port}"; then
        echo "[ERROR] SSH tunnel on local port ${local_port} did not become active."
        return 1
    fi

    sleep 2
    mount_nfs_share "${mount_point}" "${nfs_share}" "${local_port}"
}

###############################################################################
# Main Loop: Process Each Server and Its Mount Points
###############################################################################
for server in "${SERVERS[@]}"; do
    SSH_USER=$(jq -r ".[\"${server}\"].SSH_USER" "$CONFIG_FILE")
    SSH_SERVER=$(jq -r ".[\"${server}\"].SSH_SERVER" "$CONFIG_FILE")
    SSH_SERVER_PORT=$(jq -r ".[\"${server}\"].SSH_SERVER_PORT" "$CONFIG_FILE")
    REMOTE_NFS_PORT=$(jq -r ".[\"${server}\"].REMOTE_NFS_PORT" "$CONFIG_FILE")
    LOCAL_PORT_BASE=$(jq -r ".[\"${server}\"].LOCAL_PORT_BASE" "$CONFIG_FILE")

    readarray -t MOUNT_POINTS < <(jq -r ".[\"${server}\"].MOUNT_POINTS[]" "$CONFIG_FILE")
    readarray -t NFS_SHARES < <(jq -r ".[\"${server}\"].NFS_SHARES[]" "$CONFIG_FILE")

    echo "-------------------------------------------------"
    echo "[INFO] Processing server: ${SSH_SERVER}"

    # Loop over each mount configuration for the current server.
    for i in "${!MOUNT_POINTS[@]}"; do
        MOUNT_POINT="${MOUNT_POINTS[$i]}"
        NFS_SHARE="${NFS_SHARES[$i]}"
        # Calculate a unique local port: base + index offset
        LOCAL_PORT=$(( LOCAL_PORT_BASE + i ))

        echo "-------------------------------------------------"
        echo "[INFO] Setting up mount for ${MOUNT_POINT}"
        echo "[INFO] NFS Share: ${NFS_SHARE}"
        echo "[INFO] Using local port: ${LOCAL_PORT}"

        # Check existing mounts before tunnel setup. A stale mounted path may
        # need to be detached even when SSH cannot currently reconnect.
        if is_nfs_mounted "${MOUNT_POINT}"; then
            if ! is_mount_accessible "${MOUNT_POINT}"; then
                if recover_nfs_mount "${MOUNT_POINT}" "${NFS_SHARE}" "${LOCAL_PORT}" "${REMOTE_NFS_PORT}" "${SSH_SERVER_PORT}" "${SSH_USER}" "${SSH_SERVER}"; then
                    echo "[SUCCESS] Recovered ${MOUNT_POINT}."
                else
                    echo "[ERROR] Recovery failed for ${MOUNT_POINT}."
                fi
            else
                echo "[INFO] NFS share is mounted and accessible at ${MOUNT_POINT}."
            fi
        else
            # Check and (re)establish the SSH tunnel if needed.
            if ! is_tunnel_active "${LOCAL_PORT}"; then
                echo "[INFO] SSH Tunnel on port ${LOCAL_PORT} is down. Attempting to reconnect..."
                start_ssh_tunnel "${LOCAL_PORT}" "${REMOTE_NFS_PORT}" "${SSH_SERVER_PORT}" "${SSH_USER}" "${SSH_SERVER}"

                if is_tunnel_active "${LOCAL_PORT}"; then
                    echo "[SUCCESS] SSH Tunnel established on local port ${LOCAL_PORT}."
                else
                    echo "[ERROR] Failed to establish SSH tunnel for mount ${MOUNT_POINT}!"
                    continue  # Skip mounting for this configuration if tunnel fails
                fi
            else
                echo "[INFO] SSH Tunnel already active on port ${LOCAL_PORT}."
            fi

            # Ensure the mount point directory exists.
            if [ ! -d "${MOUNT_POINT}" ]; then
                echo "[INFO] Creating mount point directory: ${MOUNT_POINT}"
                sudo mkdir -p "${MOUNT_POINT}"
            fi

            echo "[INFO] NFS share is not mounted at ${MOUNT_POINT}. Attempting to mount..."
            mount_nfs_share "${MOUNT_POINT}" "${NFS_SHARE}" "${LOCAL_PORT}"
        fi

    done
done

echo "-------------------------------------------------"
echo "[INFO] All server mount configurations processed."
