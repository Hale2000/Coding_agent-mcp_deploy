#!/usr/bin/env python3
"""
Spring Boot Jar包自动部署工具 - MCP版本
支持腾讯云、阿里云、华为云等云服务器
功能：SSH连接、Java环境检查安装、Nginx配置、数据库/Redis检查、Jar包上传部署、日志诊断
"""

import os
import sys

if sys.platform == 'win32' and sys.version_info >= (3, 14):
    try:
        import asyncio
    except OSError:
        import ctypes
        _overlapped_module = sys.modules.get('_overlapped')
        if _overlapped_module is None:
            import ctypes
            import importlib.util
            spec = importlib.util.find_spec('_overlapped')
            if spec:
                _overlapped = importlib.util.module_from_spec(spec)
                sys.modules['_overlapped'] = _overlapped

import json
import time
import re
import zipfile
import shutil
from pathlib import Path
from dataclasses import dataclass, asdict
from typing import Optional, Dict, List, Tuple
from contextlib import contextmanager
from collections import defaultdict

from fastmcp import FastMCP


mcp = FastMCP("mcp-deploy")


@dataclass
class ServerConfig:
    host: str = ""
    port: int = 22
    user: str = "root"
    password: Optional[str] = ""
    private_key_path: Optional[str] = None
    cloud_provider: str = "tencent"


@dataclass
class DeployConfig:
    jar_path: str = ""
    app_name: str = ""
    server_port: int = 8080
    nginx_port: int = 80
    domain: Optional[str] = None
    deploy_path: str = "/tmp/deploy"
    java_version: str = "21"
    use_redis: bool = False
    use_mysql: bool = False
    use_mariadb: bool = False
    use_nginx: bool = True


@dataclass
class DatabaseConfig:
    host: str = "localhost"
    port: int = 3306
    user: str = "root"
    password: str = ""
    database: str = ""
    db_type: str = "mysql"
    mysql_version: str = "8.0"
    mariadb_version: str = "10.11"
    redis_version: str = "7.0"
    redis_port: int = 6379


class ConfigManager:
    CONFIG_FILE = "config.json"
    
    def __init__(self, config_path: Optional[str] = None):
        if config_path:
            self.config_file = Path(config_path)
        else:
            self.config_file = Path(__file__).parent / self.CONFIG_FILE
        self._config_cache = None
    
    def load_config(self) -> Dict:
        if self.config_file.exists():
            with open(self.config_file, 'r', encoding='utf-8') as f:
                self._config_cache = json.load(f)
            return self._config_cache
        return {"ServerConfig": {}, "DeployConfig": {}, "DatabaseConfig": {}}
    
    def save_config(self, config: Dict):
        with open(self.config_file, 'w', encoding='utf-8') as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        self._config_cache = config
    
    def get_server_config(self) -> ServerConfig:
        config = self.load_config()
        return ServerConfig(**config.get("ServerConfig", {}))
    
    def save_server_config(self, server_config: ServerConfig):
        config = self.load_config()
        config["ServerConfig"] = asdict(server_config)
        self.save_config(config)
    
    def get_deploy_config(self) -> DeployConfig:
        config = self.load_config()
        return DeployConfig(**config.get("DeployConfig", {}))
    
    def save_deploy_config(self, deploy_config: DeployConfig):
        config = self.load_config()
        config["DeployConfig"] = asdict(deploy_config)
        self.save_config(config)
    
    def get_database_config(self) -> DatabaseConfig:
        config = self.load_config()
        return DatabaseConfig(**config.get("DatabaseConfig", {}))
    
    def save_database_config(self, db_config: DatabaseConfig):
        config = self.load_config()
        config["DatabaseConfig"] = asdict(db_config)
        self.save_config(config)


config_manager = ConfigManager()
ssh_manager = None


class SSHManager:
    def __init__(self, config: ServerConfig):
        self.config = config
        self.client = None
        self.sftp = None
    
    def connect(self) -> bool:
        try:
            import paramiko
            from paramiko import SSHClient, SFTPClient
            
            self.client = SSHClient()
            self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            
            connect_kwargs = {
                "hostname": self.config.host,
                "port": self.config.port,
                "username": self.config.user,
                "timeout": 30
            }
            
            if self.config.private_key_path and os.path.exists(self.config.private_key_path):
                private_key = paramiko.RSAKey.from_private_key_file(self.config.private_key_path)
                connect_kwargs["pkey"] = private_key
            elif self.config.password:
                connect_kwargs["password"] = self.config.password
            else:
                return False
            
            self.client.connect(**connect_kwargs)
            self.sftp = self.client.open_sftp()
            return True
        except Exception as e:
            print(f"SSH连接失败: {e}")
            return False
    
    def disconnect(self):
        if self.sftp:
            self.sftp.close()
        if self.client:
            self.client.close()
    
    def execute_command(self, command: str, sudo: bool = False) -> Tuple[int, str, str]:
        if not self.client:
            raise RuntimeError("SSH未连接")
        
        if sudo and self.config.password:
            command = f"echo '{self.config.password}' | su -c '{command}'"
        
        stdin, stdout, stderr = self.client.exec_command(command)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode('utf-8', errors='ignore')
        err = stderr.read().decode('utf-8', errors='ignore')
        return exit_code, out, err
    
    def upload_file(self, local_path: str, remote_path: str):
        if not self.sftp:
            raise RuntimeError("SFTP未连接")
        remote_dir = os.path.dirname(remote_path)
        self.execute_command(f"mkdir -p {remote_dir}")
        self.sftp.put(local_path, remote_path)
    
    def file_exists(self, remote_path: str) -> bool:
        try:
            self.sftp.stat(remote_path)
            return True
        except FileNotFoundError:
            return False


@mcp.tool()
def load_config() -> Dict:
    """加载 config.json 配置文件"""
    return config_manager.load_config()


@mcp.tool()
def save_config(config: Dict) -> bool:
    """保存配置到 config.json 文件"""
    try:
        config_manager.save_config(config)
        return True
    except Exception as e:
        print(f"保存配置失败: {e}")
        return False


@mcp.tool()
def ssh_connect() -> Dict:
    """连接到服务器，使用 config.json 中的 ServerConfig"""
    global ssh_manager
    server_config = config_manager.get_server_config()
    ssh_manager = SSHManager(server_config)
    success = ssh_manager.connect()
    return {
        "success": success,
        "host": server_config.host,
        "message": "连接成功" if success else "连接失败"
    }


@mcp.tool()
def ssh_disconnect() -> Dict:
    """断开 SSH 连接"""
    global ssh_manager
    if ssh_manager:
        ssh_manager.disconnect()
        ssh_manager = None
        return {"success": True, "message": "已断开连接"}
    return {"success": False, "message": "未建立连接"}


@mcp.tool()
def ssh_execute_command(command: str, sudo: bool = False) -> Dict:
    """在远程服务器执行命令"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    try:
        exit_code, out, err = ssh_manager.execute_command(command, sudo)
        return {
            "success": exit_code == 0,
            "exit_code": exit_code,
            "stdout": out,
            "stderr": err
        }
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
def ssh_upload_file(local_path: str, remote_path: str) -> Dict:
    """上传文件到服务器"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    try:
        ssh_manager.upload_file(local_path, remote_path)
        return {"success": True, "message": f"文件已上传: {local_path} -> {remote_path}"}
    except Exception as e:
        return {"success": False, "message": str(e)}


@mcp.tool()
def check_java() -> Dict:
    """检查当前服务器是否存在 Java 环境"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    exit_code, out, err = ssh_manager.execute_command("java -version")
    if exit_code == 0:
        version_match = re.search(r'(?:openjdk|java) version "?(\d+)(?:\.\d+)*"?', out + err, re.IGNORECASE)
        if version_match:
            version = version_match.group(1)
            return {"success": True, "exists": True, "version": version}
    return {"success": True, "exists": False, "version": None}


@mcp.tool()
def install_java(version: str = "21") -> Dict:
    """安装指定版本的 Java 环境"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    print(f"正在安装 Java {version}...")
    exit_code, out, _ = ssh_manager.execute_command("cat /etc/os-release | grep -E '^ID='")
    os_id = out.strip().replace('ID=', '').replace('"', '')
    
    if os_id in ['ubuntu', 'debian']:
        commands = [
            "apt-get update",
            f"apt-get install -y openjdk-{version}-jdk",
        ]
    elif os_id in ['centos', 'rhel', 'fedora', 'rocky', 'almalinux']:
        commands = [
            "yum update -y",
            f"yum install -y java-{version}-openjdk java-{version}-openjdk-devel",
        ]
    else:
        return {"success": False, "message": f"不支持的Linux发行版: {os_id}"}
    
    for cmd in commands:
        exit_code, out, err = ssh_manager.execute_command(cmd, sudo=True)
        if exit_code != 0:
            return {"success": False, "message": f"命令执行失败: {cmd}, 错误: {err}"}
    
    exit_code, out, _ = ssh_manager.execute_command("readlink -f $(which java) | sed 's:/bin/java::' | sed 's:/jre::'")
    java_home = out.strip()
    if not java_home or java_home == "which java":
        java_home = f"/usr/lib/jvm/java-{version}-openjdk"
    
    env_content = f"""
export JAVA_HOME={java_home}
export PATH=$JAVA_HOME/bin:$PATH
export CLASSPATH=.:$JAVA_HOME/lib
"""
    ssh_manager.execute_command(f"echo '{env_content}' > /etc/profile.d/java.sh", sudo=True)
    ssh_manager.execute_command("chmod +x /etc/profile.d/java.sh", sudo=True)
    
    deploy_config = config_manager.get_deploy_config()
    deploy_config.java_version = version
    config_manager.save_deploy_config(deploy_config)
    
    return {"success": True, "message": f"Java {version} 安装完成，JAVA_HOME={java_home}", "java_home": java_home}


@mcp.tool()
def verify_java(required_version: str = "21") -> Dict:
    """验证当前 Java 环境是否正确"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    java_check = check_java()
    if not java_check["exists"]:
        return {"success": False, "valid": False, "message": "Java 未安装"}
    
    current_version = java_check["version"]
    if current_version == required_version or (required_version == "8" and current_version.startswith("1.8")):
        exit_code, out, _ = ssh_manager.execute_command("echo $JAVA_HOME")
        if exit_code == 0 and out.strip():
            return {"success": True, "valid": True, "version": current_version, "java_home": out.strip()}
        else:
            install_java(required_version)
            return verify_java(required_version)
    
    return {"success": True, "valid": False, "current_version": current_version, "required_version": required_version}


@mcp.tool()
def check_nginx() -> Dict:
    """检查当前服务器是否存在 Nginx"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    exit_code, out, _ = ssh_manager.execute_command("nginx -v")
    if exit_code == 0:
        version_match = re.search(r'nginx/(\d+\.\d+\.\d+)', out)
        if version_match:
            return {"success": True, "exists": True, "version": version_match.group(1)}
    return {"success": True, "exists": False, "version": None}


@mcp.tool()
def install_nginx() -> Dict:
    """安装 Nginx"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    print("正在安装 Nginx...")
    exit_code, out, _ = ssh_manager.execute_command("cat /etc/os-release | grep -E '^ID='")
    os_id = out.strip().replace('ID=', '').replace('"', '')
    
    if os_id in ['ubuntu', 'debian']:
        commands = [
            "apt-get update",
            "apt-get install -y nginx",
            "systemctl enable nginx"
        ]
    elif os_id in ['centos', 'rhel', 'fedora', 'rocky', 'almalinux']:
        commands = [
            "yum install -y epel-release",
            "yum install -y nginx",
            "systemctl enable nginx"
        ]
    else:
        return {"success": False, "message": f"不支持的Linux发行版: {os_id}"}
    
    for cmd in commands:
        exit_code, out, err = ssh_manager.execute_command(cmd, sudo=True)
        if exit_code != 0:
            return {"success": False, "message": f"命令执行失败: {cmd}, 错误: {err}"}
    
    return {"success": True, "message": "Nginx 安装完成"}


@mcp.tool()
def configure_nginx(app_name: str, backend_port: int, domain: Optional[str] = None, frontend_port: int = 80) -> Dict:
    """配置 Nginx 反向代理"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    server_name = domain if domain else "_"
    config_content = f"""
server {{
    listen {frontend_port};
    server_name {server_name};
    
    client_max_body_size 100M;
    
    location / {{
        proxy_pass http://127.0.0.1:{backend_port};
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_connect_timeout 60s;
        proxy_send_timeout 60s;
        proxy_read_timeout 60s;
    }}
    
    location /health {{
        access_log off;
        return 200 "healthy\\n";
        add_header Content-Type text/plain;
    }}
}}
"""
    config_path = f"/etc/nginx/conf.d/{app_name}.conf"
    ssh_manager.execute_command(f"cat > {config_path} << 'EOF'\n{config_content}\nEOF", sudo=True)
    
    exit_code, out, err = ssh_manager.execute_command("nginx -t", sudo=True)
    if exit_code != 0:
        return {"success": False, "message": f"Nginx配置测试失败: {err}"}
    
    ssh_manager.execute_command("systemctl reload nginx", sudo=True)
    
    deploy_config = config_manager.get_deploy_config()
    deploy_config.app_name = app_name
    deploy_config.server_port = backend_port
    deploy_config.nginx_port = frontend_port
    deploy_config.domain = domain
    config_manager.save_deploy_config(deploy_config)
    
    return {"success": True, "message": "Nginx 反向代理配置完成"}


@mcp.tool()
def verify_nginx() -> Dict:
    """验证 Nginx 配置是否正确"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    nginx_check = check_nginx()
    if not nginx_check["exists"]:
        return {"success": False, "valid": False, "message": "Nginx 未安装"}
    
    exit_code, out, err = ssh_manager.execute_command("nginx -t", sudo=True)
    if exit_code != 0:
        return {"success": True, "valid": False, "message": f"Nginx 配置错误: {err}"}
    
    return {"success": True, "valid": True, "version": nginx_check["version"]}


@mcp.tool()
def check_mysql() -> Dict:
    """检查当前服务器是否存在 MySQL"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    exit_code, out, _ = ssh_manager.execute_command("mysql --version")
    if exit_code == 0:
        version_match = re.search(r'(\d+\.\d+\.\d+)', out)
        if version_match:
            return {"success": True, "exists": True, "type": "mysql", "version": version_match.group(1)}
    return {"success": True, "exists": False, "type": None, "version": None}


@mcp.tool()
def check_mariadb() -> Dict:
    """检查当前服务器是否存在 MariaDB"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    exit_code, out, _ = ssh_manager.execute_command("mariadb --version 2>/dev/null || mysql --version")
    if exit_code == 0:
        if "mariadb" in out.lower():
            version_match = re.search(r'(\d+\.\d+\.\d+)', out)
            if version_match:
                return {"success": True, "exists": True, "type": "mariadb", "version": version_match.group(1)}
    return check_mysql()


@mcp.tool()
def install_mysql(version: str = "8.0") -> Dict:
    """安装 MySQL"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    print(f"正在安装 MySQL {version}...")
    exit_code, out, _ = ssh_manager.execute_command("cat /etc/os-release | grep -E '^ID='")
    os_id = out.strip().replace('ID=', '').replace('"', '')
    
    if os_id in ['ubuntu', 'debian']:
        commands = [
            "apt-get update",
            "apt-get install -y mysql-server",
            "systemctl enable mysql",
            "systemctl start mysql"
        ]
    elif os_id in ['centos', 'rhel', 'fedora', 'rocky', 'almalinux']:
        commands = [
            "yum install -y mysql-server",
            "systemctl enable mysqld",
            "systemctl start mysqld"
        ]
    else:
        return {"success": False, "message": f"不支持的Linux发行版: {os_id}"}
    
    for cmd in commands:
        exit_code, out, err = ssh_manager.execute_command(cmd, sudo=True)
        if exit_code != 0:
            print(f"警告: 命令执行可能有问题: {cmd}")
    
    db_config = config_manager.get_database_config()
    db_config.db_type = "mysql"
    db_config.mysql_version = version
    config_manager.save_database_config(db_config)
    
    return {"success": True, "message": "MySQL 安装完成"}


@mcp.tool()
def install_mariadb(version: str = "10.11") -> Dict:
    """安装 MariaDB"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    print(f"正在安装 MariaDB {version}...")
    exit_code, out, _ = ssh_manager.execute_command("cat /etc/os-release | grep -E '^ID='")
    os_id = out.strip().replace('ID=', '').replace('"', '')
    
    if os_id in ['ubuntu', 'debian']:
        commands = [
            "apt-get update",
            "apt-get install -y mariadb-server",
            "systemctl enable mariadb",
            "systemctl start mariadb"
        ]
    elif os_id in ['centos', 'rhel', 'fedora', 'rocky', 'almalinux']:
        commands = [
            "yum install -y mariadb-server",
            "systemctl enable mariadb",
            "systemctl start mariadb"
        ]
    else:
        return {"success": False, "message": f"不支持的Linux发行版: {os_id}"}
    
    for cmd in commands:
        exit_code, out, err = ssh_manager.execute_command(cmd, sudo=True)
        if exit_code != 0:
            print(f"警告: 命令执行可能有问题: {cmd}")
    
    db_config = config_manager.get_database_config()
    db_config.db_type = "mariadb"
    db_config.mariadb_version = version
    config_manager.save_database_config(db_config)
    
    return {"success": True, "message": "MariaDB 安装完成"}


@mcp.tool()
def verify_database(db_type: str = "mysql") -> Dict:
    """验证数据库是否正确安装"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    if db_type == "mariadb":
        db_check = check_mariadb()
    else:
        db_check = check_mysql()
    
    if not db_check["exists"]:
        return {"success": False, "valid": False, "message": f"{db_type} 未安装"}
    
    return {"success": True, "valid": True, "type": db_check["type"], "version": db_check["version"]}


@mcp.tool()
def check_redis() -> Dict:
    """检查当前服务器是否存在 Redis"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    exit_code, out, _ = ssh_manager.execute_command("redis-server --version")
    if exit_code == 0:
        version_match = re.search(r'v=(\d+\.\d+\.\d+)', out)
        if version_match:
            return {"success": True, "exists": True, "version": version_match.group(1)}
    return {"success": True, "exists": False, "version": None}


@mcp.tool()
def install_redis(version: str = "7.0") -> Dict:
    """安装 Redis"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    print(f"正在安装 Redis {version}...")
    exit_code, out, _ = ssh_manager.execute_command("cat /etc/os-release | grep -E '^ID='")
    os_id = out.strip().replace('ID=', '').replace('"', '')
    
    if os_id in ['ubuntu', 'debian']:
        commands = [
            "apt-get update",
            "apt-get install -y redis-server",
            "systemctl enable redis-server",
            "systemctl start redis-server"
        ]
    elif os_id in ['centos', 'rhel', 'fedora', 'rocky', 'almalinux']:
        commands = [
            "yum install -y epel-release",
            "yum install -y redis",
            "systemctl enable redis",
            "systemctl start redis"
        ]
    else:
        return {"success": False, "message": f"不支持的Linux发行版: {os_id}"}
    
    for cmd in commands:
        exit_code, out, err = ssh_manager.execute_command(cmd, sudo=True)
        if exit_code != 0:
            print(f"警告: 命令执行可能有问题: {cmd}")
    
    db_config = config_manager.get_database_config()
    db_config.redis_version = version
    config_manager.save_database_config(db_config)
    
    return {"success": True, "message": "Redis 安装完成"}


@mcp.tool()
def analyze_jar(jar_path: str) -> Dict:
    """分析 Jar 包信息"""
    info = {
        "spring_boot_version": None,
        "java_version": None,
        "application_name": None,
        "server_port": 8080,
        "use_redis": False,
        "use_mysql": False,
        "use_mariadb": False
    }
    
    try:
        with zipfile.ZipFile(jar_path, 'r') as jar:
            try:
                manifest_content = jar.read('META-INF/MANIFEST.MF').decode('utf-8')
            except:
                manifest_content = None
            
            app_config = None
            for config_file in ['BOOT-INF/classes/application.yml', 
                               'BOOT-INF/classes/application.yaml',
                               'BOOT-INF/classes/application.properties']:
                try:
                    app_config = jar.read(config_file).decode('utf-8')
                    break
                except:
                    continue
            
            if app_config:
                port_match = re.search(r'server:\s*\n\s*port:\s*(\d+)', app_config)
                if port_match:
                    info["server_port"] = int(port_match.group(1))
                
                if 'redis' in app_config.lower():
                    info["use_redis"] = True
                
                if 'mysql' in app_config.lower():
                    info["use_mysql"] = True
                elif 'mariadb' in app_config.lower():
                    info["use_mariadb"] = True
            
            if manifest_content:
                sb_version = re.search(r'Spring-Boot-Version:\s*(.+)', manifest_content)
                if sb_version:
                    info["spring_boot_version"] = sb_version.group(1).strip()
    
    except Exception as e:
        return {"success": False, "message": f"分析Jar包时出错: {e}"}
    
    return {"success": True, "info": info}


@mcp.tool()
def deploy_jar(jar_path: str, app_name: Optional[str] = None) -> Dict:
    """部署 Jar 包到服务器"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    deploy_config = config_manager.get_deploy_config()
    db_config = config_manager.get_database_config()
    
    if not app_name:
        app_name = Path(jar_path).stem.replace("-", "_")
    
    jar_info_result = analyze_jar(jar_path)
    if not jar_info_result["success"]:
        return jar_info_result
    
    jar_info = jar_info_result["info"]
    
    deploy_config.jar_path = jar_path
    deploy_config.app_name = app_name
    deploy_config.server_port = jar_info.get("server_port", 8080)
    deploy_config.use_redis = jar_info.get("use_redis", False)
    deploy_config.use_mysql = jar_info.get("use_mysql", False)
    deploy_config.use_mariadb = jar_info.get("use_mariadb", False)
    config_manager.save_deploy_config(deploy_config)
    
    remote_jar_path = f"{deploy_config.deploy_path}/{app_name}/{app_name}.jar"
    ssh_manager.execute_command(f"mkdir -p {deploy_config.deploy_path}/{app_name}")
    ssh_manager.upload_file(jar_path, remote_jar_path)
    
    service_content = f"""[Unit]
Description={app_name} Spring Boot Application
After=network.target

[Service]
Type=simple
User=root
Environment="JAVA_HOME=/usr/lib/jvm/java-{deploy_config.java_version}-openjdk"
Environment="PATH=$JAVA_HOME/bin:$PATH"
WorkingDirectory={os.path.dirname(remote_jar_path)}
ExecStart=/usr/lib/jvm/java-{deploy_config.java_version}-openjdk/bin/java -jar {remote_jar_path}
SuccessExitStatus=143
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""
    service_path = f"/etc/systemd/system/{app_name}.service"
    ssh_manager.execute_command(f"cat > {service_path} << 'EOF'\n{service_content}\nEOF", sudo=True)
    ssh_manager.execute_command("systemctl daemon-reload", sudo=True)
    ssh_manager.execute_command(f"systemctl enable {app_name}", sudo=True)
    
    ssh_manager.execute_command(f"systemctl stop {app_name}", sudo=True)
    
    exit_code, out, err = ssh_manager.execute_command(f"systemctl start {app_name}", sudo=True)
    if exit_code != 0:
        return {"success": False, "message": f"启动失败: {err}"}
    
    time.sleep(5)
    
    exit_code, out, _ = ssh_manager.execute_command(f"systemctl status {app_name}")
    if "active (running)" in out:
        return {"success": True, "message": f"应用 {app_name} 部署并启动成功", "app_name": app_name}
    else:
        return {"success": True, "message": f"应用 {app_name} 已部署，但可能未正常启动", "app_name": app_name}


@mcp.tool()
def stop_app(app_name: str) -> Dict:
    """停止应用"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    ssh_manager.execute_command(f"systemctl stop {app_name}", sudo=True)
    exit_code, out, _ = ssh_manager.execute_command(f"ps aux | grep '{app_name}.jar' | grep -v grep")
    if exit_code == 0 and out.strip():
        ssh_manager.execute_command(f"pkill -f '{app_name}.jar'", sudo=True)
    
    return {"success": True, "message": f"应用 {app_name} 已停止"}


@mcp.tool()
def start_app(app_name: str) -> Dict:
    """启动应用"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    exit_code, out, err = ssh_manager.execute_command(f"systemctl start {app_name}", sudo=True)
    if exit_code != 0:
        return {"success": False, "message": f"启动失败: {err}"}
    
    time.sleep(5)
    
    exit_code, out, _ = ssh_manager.execute_command(f"systemctl status {app_name}")
    if "active (running)" in out:
        return {"success": True, "message": f"应用 {app_name} 启动成功"}
    else:
        return {"success": True, "message": f"应用 {app_name} 可能未正常启动"}


@mcp.tool()
def get_app_logs(app_name: str, lines: int = 50) -> Dict:
    """获取应用日志"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    exit_code, out, _ = ssh_manager.execute_command(f"journalctl -u {app_name} -n {lines} --no-pager")
    return {"success": True, "logs": out}


@mcp.tool()
def analyze_logs(app_name: str) -> Dict:
    """分析应用日志并检测问题"""
    global ssh_manager
    if not ssh_manager:
        return {"success": False, "message": "未建立连接"}
    
    log_result = get_app_logs(app_name, 100)
    logs = log_result["logs"]
    
    error_patterns = {
        "port_in_use": r"Port \d+ was already in use",
        "database_connection": r"Failed to configure a DataSource|Cannot create PoolableConnectionFactory",
        "redis_connection": r"Unable to connect to Redis|Connection refused.*6379",
        "out_of_memory": r"OutOfMemoryError|Java heap space",
        "class_not_found": r"ClassNotFoundException|NoClassDefFoundError",
        "bind_exception": r"BindException|Address already in use",
        "permission_denied": r"Permission denied",
        "config_error": r"Configuration.*error|Failed to load property",
    }
    
    issues = []
    
    if "Started .* in .* seconds" in logs:
        return {"success": True, "healthy": True, "issues": []}
    
    for error_type, pattern in error_patterns.items():
        if re.search(pattern, logs, re.IGNORECASE):
            issues.append(error_type)
    
    if not issues and ("Exception" in logs or "Error" in logs):
        issues.append("unknown_error")
    
    return {"success": True, "healthy": len(issues) == 0, "issues": issues}


@mcp.tool()
def full_deploy() -> Dict:
    """完整部署流程：检查环境 -> 安装依赖 -> 部署应用 -> 配置Nginx"""
    deploy_config = config_manager.get_deploy_config()
    db_config = config_manager.get_database_config()
    
    steps = []
    success = True
    
    connect_result = ssh_connect()
    steps.append(("SSH连接", connect_result))
    if not connect_result["success"]:
        return {"success": False, "steps": steps, "message": "SSH连接失败"}
    
    java_check = check_java()
    steps.append(("检查Java", java_check))
    if not java_check["exists"]:
        install_result = install_java(deploy_config.java_version)
        steps.append(("安装Java", install_result))
        if not install_result["success"]:
            success = False
    
    if deploy_config.use_mysql:
        mysql_check = check_mysql()
        steps.append(("检查MySQL", mysql_check))
        if not mysql_check["exists"]:
            install_result = install_mysql(db_config.mysql_version)
            steps.append(("安装MySQL", install_result))
    elif deploy_config.use_mariadb:
        mariadb_check = check_mariadb()
        steps.append(("检查MariaDB", mariadb_check))
        if not mariadb_check["exists"]:
            install_result = install_mariadb(db_config.mariadb_version)
            steps.append(("安装MariaDB", install_result))
    
    if deploy_config.use_redis:
        redis_check = check_redis()
        steps.append(("检查Redis", redis_check))
        if not redis_check["exists"]:
            install_result = install_redis(db_config.redis_version)
            steps.append(("安装Redis", install_result))
    
    if deploy_config.use_nginx:
        nginx_check = check_nginx()
        steps.append(("检查Nginx", nginx_check))
        if not nginx_check["exists"]:
            install_result = install_nginx()
            steps.append(("安装Nginx", install_result))
        
        config_result = configure_nginx(
            deploy_config.app_name,
            deploy_config.server_port,
            deploy_config.domain,
            deploy_config.nginx_port
        )
        steps.append(("配置Nginx", config_result))
    
    # 检查7070端口是否被Java进程占用
    print("检查7070端口是否被占用...")
    exit_code, out, err = ssh_manager.execute_command(f"lsof -i:{deploy_config.server_port} | grep java")
    if exit_code == 0 and out.strip():
        # 端口被占用，找到并杀掉相关进程
        print("7070端口被Java进程占用，准备杀掉相关进程...")
        # 获取占用端口的进程ID
        exit_code, out, err = ssh_manager.execute_command(f"lsof -t -i:{deploy_config.server_port}")
        if exit_code == 0:
            pids = out.strip().split('\n')
            for pid in pids:
                if pid:
                    ssh_manager.execute_command(f"kill -9 {pid}", sudo=True)
                    print(f"杀掉进程 {pid}")
        # 等待进程完全退出
        time.sleep(3)
        steps.append(("清理端口占用", {"success": True, "message": f"已清理 {deploy_config.server_port} 端口占用的Java进程"}))
    else:
        steps.append(("检查端口占用", {"success": True, "message": f"{deploy_config.server_port} 端口未被Java进程占用"}))
    
    deploy_result = deploy_jar(deploy_config.jar_path, deploy_config.app_name)
    steps.append(("部署应用", deploy_result))
    if not deploy_result["success"]:
        success = False
    
    time.sleep(5)
    log_result = analyze_logs(deploy_config.app_name)
    steps.append(("日志分析", log_result))
    
    # 测试应用和 Nginx 反向代理
    print("测试应用和 Nginx 反向代理...")
    
    # 测试 Spring Boot 应用是否正常启动（直接访问应用端口）
    app_test_url = f"http://127.0.0.1:{deploy_config.server_port}/api/health"
    exit_code, out, err = ssh_manager.execute_command(f"curl -s -o /dev/null -w '%{{http_code}}' {app_test_url}")
    app_status = "正常" if exit_code == 0 and out.strip() == "200" else "异常"
    steps.append(("测试应用状态", {"success": True, "status": app_status, "url": app_test_url}))
    
    # 检查 Nginx 配置文件
    nginx_config_path = f"/etc/nginx/conf.d/{deploy_config.app_name}.conf"
    exit_code, out, err = ssh_manager.execute_command(f"cat {nginx_config_path}", sudo=True)
    steps.append(("检查Nginx配置", {"success": True, "config": out if exit_code == 0 else "配置文件不存在"}))
    
    # 测试 Nginx 服务状态
    exit_code, out, err = ssh_manager.execute_command("systemctl status nginx", sudo=True)
    nginx_service_status = "正常" if exit_code == 0 and "active (running)" in out else "异常"
    steps.append(("测试Nginx服务状态", {"success": True, "status": nginx_service_status}))
    
    # 测试 Nginx 反向代理是否正常工作（通过 Nginx 端口访问）
    nginx_test_url = f"http://127.0.0.1:{deploy_config.nginx_port}/api/health"
    exit_code, out, err = ssh_manager.execute_command(f"curl -s -v {nginx_test_url}")
    nginx_status = "正常" if exit_code == 0 and "200 OK" in out else "异常"
    steps.append(("测试Nginx反向代理", {"success": True, "status": nginx_status, "url": nginx_test_url, "details": out if exit_code != 0 else ""}))
    
    # 构建最终访问地址
    if deploy_config.domain:
        final_url = f"http://{deploy_config.domain}:{deploy_config.nginx_port}"
    else:
        server_config = config_manager.get_server_config()
        final_url = f"http://{server_config.host}:{deploy_config.nginx_port}"
    
    return {
        "success": success, 
        "steps": steps,
        "message": "部署完成",
        "access_url": final_url,
        "api_health_url": f"{final_url}/api/health"
    }


@mcp.tool()
def fast_deploy() -> Dict:
    """快速部署流程：检查工作环境 -> 部署应用 -> 配置Nginx（如需）"""
    deploy_config = config_manager.get_deploy_config()
    
    steps = []
    success = True
    
    # SSH连接
    connect_result = ssh_connect()
    steps.append(("SSH连接", connect_result))
    if not connect_result["success"]:
        return {"success": False, "steps": steps, "message": "SSH连接失败"}
    
    # 快速检查工作环境
    print("快速检查工作环境...")
    
    # 检查Java是否存在（只检查，不安装）
    java_check = check_java()
    steps.append(("检查Java", java_check))
    if not java_check["exists"]:
        return {"success": False, "steps": steps, "message": "Java环境不存在，请先运行full_deploy安装环境"}
    
    # 检查Nginx是否存在（如果需要）
    if deploy_config.use_nginx:
        nginx_check = check_nginx()
        steps.append(("检查Nginx", nginx_check))
        if not nginx_check["exists"]:
            return {"success": False, "steps": steps, "message": "Nginx环境不存在，请先运行full_deploy安装环境"}
    
    # 检查7070端口是否被Java进程占用
    print("检查7070端口是否被占用...")
    exit_code, out, err = ssh_manager.execute_command(f"lsof -i:{deploy_config.server_port} | grep java")
    if exit_code == 0 and out.strip():
        # 端口被占用，找到并杀掉相关进程
        print("7070端口被Java进程占用，准备杀掉相关进程...")
        # 获取占用端口的进程ID
        exit_code, out, err = ssh_manager.execute_command(f"lsof -t -i:{deploy_config.server_port}")
        if exit_code == 0:
            pids = out.strip().split('\n')
            for pid in pids:
                if pid:
                    ssh_manager.execute_command(f"kill -9 {pid}", sudo=True)
                    print(f"杀掉进程 {pid}")
        # 等待进程完全退出
        time.sleep(3)
        steps.append(("清理端口占用", {"success": True, "message": f"已清理 {deploy_config.server_port} 端口占用的Java进程"}))
    else:
        steps.append(("检查端口占用", {"success": True, "message": f"{deploy_config.server_port} 端口未被Java进程占用"}))
    
    # 部署应用
    deploy_result = deploy_jar(deploy_config.jar_path, deploy_config.app_name)
    steps.append(("部署应用", deploy_result))
    if not deploy_result["success"]:
        success = False
    
    # 配置Nginx（如果需要）
    if deploy_config.use_nginx:
        config_result = configure_nginx(
            deploy_config.app_name,
            deploy_config.server_port,
            deploy_config.domain,
            deploy_config.nginx_port
        )
        steps.append(("配置Nginx", config_result))
    
    # 分析日志
    time.sleep(5)
    log_result = analyze_logs(deploy_config.app_name)
    steps.append(("日志分析", log_result))
    
    # 测试应用和Nginx反向代理
    print("测试应用和 Nginx 反向代理...")
    
    # 测试Spring Boot应用是否正常启动（直接访问应用端口）
    app_test_url = f"http://127.0.0.1:{deploy_config.server_port}/api/health"
    exit_code, out, err = ssh_manager.execute_command(f"curl -s -o /dev/null -w '%{{http_code}}' {app_test_url}")
    app_status = "正常" if exit_code == 0 and out.strip() == "200" else "异常"
    steps.append(("测试应用状态", {"success": True, "status": app_status, "url": app_test_url}))
    
    # 测试Nginx反向代理是否正常工作（通过Nginx端口访问）
    if deploy_config.use_nginx:
        nginx_test_url = f"http://127.0.0.1:{deploy_config.nginx_port}/api/health"
        exit_code, out, err = ssh_manager.execute_command(f"curl -s -v {nginx_test_url}")
        nginx_status = "正常" if exit_code == 0 and "200 OK" in out else "异常"
        steps.append(("测试Nginx反向代理", {"success": True, "status": nginx_status, "url": nginx_test_url, "details": out if exit_code != 0 else ""}))
    
    # 构建最终访问地址
    if deploy_config.domain:
        final_url = f"http://{deploy_config.domain}:{deploy_config.nginx_port}"
    else:
        server_config = config_manager.get_server_config()
        final_url = f"http://{server_config.host}:{deploy_config.nginx_port}"
    
    return {
        "success": success, 
        "steps": steps,
        "message": "快速部署完成",
        "access_url": final_url,
        "api_health_url": f"{final_url}/api/health"
    }


if __name__ == "__main__":
    mcp.run()
