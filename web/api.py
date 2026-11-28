"""
ChanAnalyzer FastAPI 后端服务 - 真实数据版

提供仪表板数据接口，支持缠论买卖点扫描、市场概况等功能

使用 importlib 直接导入子模块，避免触发 ChanAnalyzer/__init__.py 的阻塞导入

多用户支持：
- 使用进程池绕过GIL，支持真正并发的扫描任务
- 用户会话隔离，每个用户的扫描结果独立存储
"""
import os
import sys
import random

import json
import asyncio
import importlib
import multiprocessing
import threading
from pathlib import Path
from datetime import datetime, timedelta
from typing import List, Dict, Any, Optional
from functools import lru_cache
from collections import defaultdict
import pandas as pd

from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from dotenv import load_dotenv

# 导入用户认证模块
from web.auth import (
    get_current_user,
    get_current_admin,
    get_user_cache_file,
    get_user_status_file,
    verify_token,
    create_token,
    register_user,
    authenticate,
    get_user_by_id,
    ensure_admin_account,
    MIN_PASSWORD_LENGTH,
)
from web.captcha import generate_captcha, verify_captcha
from web.security import TOKEN_EXPIRE_HOURS, hash_password
from sqlalchemy.exc import IntegrityError

from ChanAnalyzer.database import init_db, get_db, User, VerificationCode
from web.usage import (
    assert_approved,
    consume_ai_usage,
    refund_ai_usage,
    reset_ai_usage,
    AI_DAILY_LIMIT,
)
from web.mail import validate_email, send_mail_code, send_mail

# 添加项目路径
PROJECT_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 加载 .env 文件
env_path = PROJECT_ROOT / '.env'
load_dotenv(dotenv_path=env_path)

# ============ 延迟导入辅助函数 ============
# 使用 importlib 直接导入子模块，绕过包的 __init__.py

def import_stock_pool():
    """导入 StockPool 类（绕过 ChanAnalyzer/__init__.py）"""
    return importlib.import_module('ChanAnalyzer.stock_pool').StockPool

def import_chan_analyzer():
    """导入 ChanAnalyzer 类（绕过 ChanAnalyzer/__init__.py）"""
    return importlib.import_module('ChanAnalyzer.analyzer').ChanAnalyzer


def import_multi_ai_analyzer():
    """导入 MultiAIAnalyzer 类（绕过 ChanAnalyzer/__init__.py）"""
    return importlib.import_module('ChanAnalyzer.multi_ai_analyzer').MultiAIAnalyzer


def import_sector_flow():
    """导入 sector_flow 模块（绕过 ChanAnalyzer/__init__.py）"""
    return importlib.import_module('ChanAnalyzer.sector_flow')



# 导入扫描模块（复用已有逻辑）
import scan_stocks_cache

# ============ 应用初始化 ============
app = FastAPI(
    title="ChanAnalyzer API",
    description="A股缠论分析系统 - 后端接口",
    version="1.0.0"
)

# CORS 跨域配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# TV UDF datafeed 路由(/tv/config|symbols|search|history,cookie 认证)
from web.tv import router as tv_router  # noqa: E402
app.include_router(tv_router)

# 挂载静态文件目录
static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    from fastapi.responses import FileResponse
    from fastapi.responses import RedirectResponse

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/")
    async def login_page():
        """登录页面"""
        login_file = static_dir / "login.html"
        if login_file.exists():
            return FileResponse(login_file)
        return RedirectResponse(url="/static/index.html", status_code=302)

    @app.get("/app")
    async def app_page():
        """应用主页面"""
        index_file = static_dir / "index.html"
        if index_file.exists():
            return FileResponse(index_file)
        return RedirectResponse(url="/static/index.html", status_code=302)

    @app.get("/register")
    async def register_page():
        """注册页面"""
        register_file = static_dir / "register.html"
        if register_file.exists():
            return FileResponse(register_file)
        return RedirectResponse(url="/static/register.html", status_code=302)

    @app.get("/admin")
    async def admin_page():
        """管理员后台页面"""
        admin_file = static_dir / "admin.html"
        if admin_file.exists():
            return FileResponse(admin_file)
        return RedirectResponse(url="/static/admin.html", status_code=302)

    @app.get("/forgot")
    async def forgot_page():
        """找回密码页面"""
        forgot_file = static_dir / "forgot.html"
        if forgot_file.exists():
            return FileResponse(forgot_file)
        return RedirectResponse(url="/static/forgot.html", status_code=302)


@app.on_event("startup")
def _startup_init():
    """启动时初始化数据库表 + 引导管理员账号（users 表必须在首次请求前创建）"""
    init_db()
    with get_db() as db:
        ensure_admin_account(db)


# ============ 管理员后台 API（/api/admin/*，均需 admin 权限）============

class StatusUpdateRequest(BaseModel):
    status: str


@app.get("/api/admin/users")
async def admin_list_users(admin_id: int = Depends(get_current_admin)):
    """列出所有用户（待审核排最前，其余按注册时间倒序）"""
    with get_db() as db:
        users = db.query(User).all()
        # pending 最前（新的在前）→ 其余按注册时间倒序
        pending = [u for u in users if u.status == 'pending']
        pending.sort(key=lambda u: u.created_at or datetime.min, reverse=True)
        others = [u for u in users if u.status != 'pending']
        others.sort(key=lambda u: u.created_at or datetime.min, reverse=True)
        ordered = pending + others
        return {
            "users": [u.to_dict() for u in ordered],
            "total": len(ordered),
            "pending_count": len(pending),
        }


@app.put("/api/admin/users/{user_id}/status")
async def admin_update_status(
    user_id: int,
    req: StatusUpdateRequest,
    admin_id: int = Depends(get_current_admin),
):
    """
    设置用户状态（禁用后该用户 token 即时失效）

    兼做注册审核：pending → active 即"通过"，pending → disabled 即"拒绝"。
    """
    if req.status not in ('active', 'disabled'):
        raise HTTPException(status_code=400, detail="status 必须为 active 或 disabled")

    with get_db() as db:
        target = db.query(User).filter(User.id == user_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        # 防止自禁用（误锁自己）
        if user_id == admin_id and req.status == 'disabled':
            raise HTTPException(status_code=400, detail="不能禁用自己的账号")
        # 防止禁用任何 admin（互相锁死，兜底靠 .env 重建）
        if target.role == 'admin' and req.status == 'disabled':
            raise HTTPException(status_code=400, detail="不能禁用管理员账号")
        target.status = req.status
        db.commit()
        db.refresh(target)
        return {"user_id": user_id, "status": target.status}


@app.post("/api/admin/users/{user_id}/usage/reset")
async def admin_reset_usage(user_id: int, admin_id: int = Depends(get_current_admin)):
    """管理员重置某用户今日 AI 分析用量（剩余次数恢复为每日上限）"""
    with get_db() as db:
        reset_ai_usage(db, user_id)
    return {"ok": True, "user_id": user_id, "ai_daily_limit": AI_DAILY_LIMIT}


@app.delete("/api/admin/users/{user_id}")
async def admin_delete_user(user_id: int, admin_id: int = Depends(get_current_admin)):
    """删除用户(硬删除)。禁止删自己 / 删管理员;同时清理该用户的扫描缓存文件。"""
    with get_db() as db:
        target = db.query(User).filter(User.id == user_id).first()
        if not target:
            raise HTTPException(status_code=404, detail="用户不存在")
        if user_id == admin_id:
            raise HTTPException(status_code=400, detail="不能删除自己")
        if target.role == 'admin':
            raise HTTPException(status_code=400, detail="不能删除管理员账号")
        username = target.username
        # 清理该用户的扫描缓存与状态文件(不存在则跳过)
        for scan_type in ('buy', 'sell'):
            get_user_cache_file(user_id, scan_type).unlink(missing_ok=True)
            get_user_status_file(user_id, scan_type).unlink(missing_ok=True)
        db.delete(target)
        db.commit()
        return {"ok": True, "deleted_id": user_id, "username": username}


@app.get("/api/health")
async def health_check():
    """健康检查"""
    return {
        "status": "healthy",
        "time": datetime.now().isoformat(),
        "message": "API is running",
        "max_concurrent_scans": MAX_CONCURRENT_SCANS,
        "max_workers": MAX_SCAN_WORKERS
    }


@app.get("/api/ping")
async def ping():
    """简单的 ping 测试"""
    return {"pong": True}


# ============ 用户认证 API ============

def _extract_token(authorization: str) -> str:
    """从 Authorization 头提取 token"""
    if not authorization:
        return ""
    return authorization[7:] if authorization.startswith("Bearer ") else authorization


@app.get("/api/auth/session")
async def get_session(authorization: str = Header(None)):
    """
    校验当前 token 并返回用户信息（强制登录：无效则 401）
    """
    token = _extract_token(authorization)
    with get_db() as db:
        user_id = verify_token(token, db)
        user = get_user_by_id(db, user_id) if user_id else None
        user_data = user.to_dict() if user else None
    if not user_data:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    return {
        "token": token,
        "user_id": user_id,
        "user": user_data,
        "expire_hours": TOKEN_EXPIRE_HOURS,
    }


@app.post("/api/auth/refresh")
async def refresh_session(authorization: str = Header(None)):
    """刷新 token（重新签发,同步续期 TV cookie）"""
    token = _extract_token(authorization)
    with get_db() as db:
        user_id = verify_token(token, db)
        user = get_user_by_id(db, user_id) if user_id else None
        if not user:
            raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
        new_token = create_token(user)
    response = JSONResponse({
        "token": new_token,
        "user_id": user_id,
        "expire_hours": TOKEN_EXPIRE_HOURS,
    })
    response.set_cookie(
        "tv_token", new_token,
        max_age=TOKEN_EXPIRE_HOURS * 3600,
        httponly=True, samesite="lax", path="/tv",
    )
    return response


@app.post("/api/auth/login")
async def login(request: Request):
    """
    用户登录验证

    请求体: { username, password }
    返回: { token, user_id, user, expire_hours }
    """
    data = await request.json()
    username = (data.get('username') or '').strip()
    password = data.get('password', '')

    with get_db() as db:
        user = authenticate(db, username, password)
        if not user:
            raise HTTPException(status_code=401, detail="账号或密码错误")
        token = create_token(user)
        user_data = user.to_dict()
    response = JSONResponse({
        "token": token,
        "user_id": user_data["id"],
        "user": user_data,
        "expire_hours": TOKEN_EXPIRE_HOURS,
    })
    # TV datafeed 专用 cookie: charting_library 的 UDF 请求不带 Authorization 头
    response.set_cookie(
        "tv_token", token,
        max_age=TOKEN_EXPIRE_HOURS * 3600,
        httponly=True, samesite="lax", path="/tv",
    )
    return response


class RegisterRequest(BaseModel):
    username: str
    password: str
    email: str
    code: str               # 邮箱验证码
    captcha_id: str
    captcha_answer: str


class SendCodeRequest(BaseModel):
    target: str             # 邮箱
    purpose: str = "register"  # register=注册  reset=找回密码


@app.post("/api/auth/send-code")
async def send_code(req: SendCodeRequest, request: Request):
    """
    发送邮箱验证码(注册 / 找回密码)

    频率限制:同邮箱 60s 内一次;同 IP 每天最多 10 次。
    请求体: { target }
    """
    email = validate_email(req.target)
    ip = request.client.host if request.client else ''
    now = datetime.now()
    with get_db() as db:
        # 同邮箱 60s 内只能发一次
        recent = db.query(VerificationCode).filter(
            VerificationCode.target == email,
            VerificationCode.created_at > now - timedelta(seconds=60),
        ).first()
        if recent:
            raise HTTPException(status_code=429, detail="请求过于频繁,请 60 秒后重试")
        # 同 IP 每天最多 10 次(防邮件轰炸)
        ip_count = db.query(VerificationCode).filter(
            VerificationCode.ip == ip,
            VerificationCode.created_at > now - timedelta(days=1),
        ).count()
        if ip_count >= 10:
            raise HTTPException(status_code=429, detail="今日请求次数过多,请明天再试")
        # 注册:邮箱已注册→拒;找回:邮箱未注册→拒
        registered = db.query(User).filter(User.email == email).first()
        if req.purpose == 'register':
            if registered:
                raise HTTPException(status_code=400, detail="该邮箱已注册,请直接登录")
        elif req.purpose == 'reset':
            if not registered:
                raise HTTPException(status_code=400, detail="该邮箱未注册")
        else:
            raise HTTPException(status_code=400, detail="无效的验证码用途")
        code = f"{random.randint(0, 999999):06d}"
        db.add(VerificationCode(
            target=email, code=code, purpose=req.purpose,
            expires_at=now + timedelta(minutes=5), ip=ip,
        ))
        db.commit()
    # 在事务外发送(SMTP 较慢);失败则删除刚写入的记录,解除 60s 限制让用户可立即重试
    try:
        send_mail_code(email, code)
    except HTTPException:
        with get_db() as db:
            db.query(VerificationCode).filter(
                VerificationCode.target == email, VerificationCode.code == code
            ).delete()
            db.commit()
        raise
    return {"ok": True, "message": "验证码已发送,请查收(注意垃圾邮件箱)"}


@app.post("/api/auth/register")
async def register(req: RegisterRequest):
    """
    用户注册(邮箱验证码 + 图形验证码双重校验)

    请求体: { username, password, email, code, captcha_id, captcha_answer }
    返回: { token, user_id, user, expire_hours }
    """
    if not verify_captcha(req.captcha_id, req.captcha_answer):
        raise HTTPException(status_code=400, detail="图形验证码错误或已失效")
    email = validate_email(req.email)
    code = (req.code or '').strip()
    if not code:
        raise HTTPException(status_code=400, detail="请输入邮箱验证码")
    with get_db() as db:
        # 邮箱唯一
        if db.query(User).filter(User.email == email).first():
            raise HTTPException(status_code=400, detail="该邮箱已注册")
        # 校验验证码:匹配 + 未过期 + 未使用
        rec = db.query(VerificationCode).filter(
            VerificationCode.target == email,
            VerificationCode.code == code,
            VerificationCode.purpose == 'register',
            VerificationCode.used.is_(False),
        ).order_by(VerificationCode.created_at.desc()).first()
        if not rec:
            raise HTTPException(status_code=400, detail="邮箱验证码错误")
        if rec.expires_at < datetime.now():
            raise HTTPException(status_code=400, detail="验证码已过期,请重新获取")
        # 创建用户(带邮箱,单事务写入);并发唯一冲突 → 友好 400
        try:
            user = register_user(db, req.username.strip(), req.password, email=email)
        except IntegrityError:
            db.rollback()
            if db.query(User).filter(User.email == email).first():
                raise HTTPException(status_code=400, detail="该邮箱已注册")
            if db.query(User).filter(User.username == req.username.strip()).first():
                raise HTTPException(status_code=400, detail="用户名已存在")
            raise HTTPException(status_code=400, detail="注册失败,请重试")
        # 用户创建成功后才作废验证码(避免"没注册成功但验证码作废")
        rec.used = True
        db.commit()
        token = create_token(user)
        user_data = user.to_dict()
    # 通知管理员审核（开关 REGISTER_NOTIFY_EMAIL + ADMIN_EMAIL；失败不影响注册结果）
    notify_to = os.getenv('REGISTER_NOTIFY_EMAIL', '').strip()
    admin_email = os.getenv('ADMIN_EMAIL', '').strip()
    if notify_to.lower() in ('true', '1', 'yes') and admin_email:
        try:
            send_mail(
                admin_email,
                "【缠论分析】新用户注册待审核",
                (
                    f"新用户 {user_data['username']} ({user_data['email']}) 已完成注册，\n"
                    f"正在等待审核。请登录管理后台 /admin 处理。"
                ),
            )
        except Exception as e:
            print(f"[register] 注册通知邮件发送失败: {e}")
    return {
        "token": token,
        "user_id": user_data["id"],
        "user": user_data,
        "expire_hours": TOKEN_EXPIRE_HOURS,
    }


class ResetPasswordRequest(BaseModel):
    email: str
    code: str
    new_password: str
    captcha_id: str
    captcha_answer: str


@app.post("/api/auth/reset-password")
async def reset_password(req: ResetPasswordRequest):
    """
    找回密码:图形验证码 + 邮箱验证码双重校验后重置密码

    重置成功后该账号所有旧 token 立即失效(token_version + 1),需用新密码重新登录。
    """
    if not verify_captcha(req.captcha_id, req.captcha_answer):
        raise HTTPException(status_code=400, detail="图形验证码错误或已失效")
    email = validate_email(req.email)
    code = (req.code or '').strip()
    if not code:
        raise HTTPException(status_code=400, detail="请输入邮箱验证码")
    if not req.new_password or len(req.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=400, detail=f"密码至少 {MIN_PASSWORD_LENGTH} 位")
    with get_db() as db:
        user = db.query(User).filter(User.email == email).first()
        if not user:
            raise HTTPException(status_code=400, detail="该邮箱未注册")
        # 校验验证码:purpose=reset + 匹配 + 未过期 + 未使用
        rec = db.query(VerificationCode).filter(
            VerificationCode.target == email,
            VerificationCode.code == code,
            VerificationCode.purpose == 'reset',
            VerificationCode.used.is_(False),
        ).order_by(VerificationCode.created_at.desc()).first()
        if not rec:
            raise HTTPException(status_code=400, detail="邮箱验证码错误")
        if rec.expires_at < datetime.now():
            raise HTTPException(status_code=400, detail="验证码已过期,请重新获取")
        # 改密码 + token_version+1(作废所有旧 token)+ 验证码置 used
        user.password_hash = hash_password(req.new_password)
        user.token_version = (user.token_version or 0) + 1
        rec.used = True
        db.commit()
    return {"ok": True, "message": "密码已重置,请用新密码登录"}


@app.get("/api/auth/me")
async def get_me(user_id: int = Depends(get_current_user)):
    """获取当前登录用户信息"""
    with get_db() as db:
        user = get_user_by_id(db, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="用户不存在")
        return user.to_dict()


@app.post("/api/auth/logout")
async def logout(user_id: int = Depends(get_current_user)):
    """登出（JWT 无状态，前端清除 token 即可）"""
    return {"ok": True}


@app.get("/api/auth/captcha")
async def get_captcha():
    """生成图形验证码，返回 base64 图片与 captcha_id"""
    import base64
    captcha_id, png_bytes = generate_captcha()
    b64 = base64.b64encode(png_bytes).decode('ascii')
    return {"captcha_id": captcha_id, "image": f"data:image/png;base64,{b64}"}


# ============ 数据缓存管理 ============
CACHE_DIR = Path(__file__).parent / "cache"
CACHE_DIR.mkdir(exist_ok=True)

SCAN_RESULTS_CACHE = CACHE_DIR / "scan_results.json"
SCAN_STATUS_FILE = CACHE_DIR / "scan_status.json"
STOCK_LIST_CACHE_FILE = CACHE_DIR / "stock_list_cache.json"

# 扫描状态（内存中）
scan_status = {
    "scanning": False,
    "progress": 0,
    "total": 0,
    "found": 0,
    "start_time": None,
    "message": "未开始",
    "last_scan_time": None
}


def load_scan_results():
    """加载扫描结果缓存"""
    if SCAN_RESULTS_CACHE.exists():
        try:
            with open(SCAN_RESULTS_CACHE, 'r', encoding='utf-8') as f:
                data = json.load(f)
            return data.get('stocks', [])
        except Exception as e:
            print(f"加载缓存失败: {e}")
    return []


def save_scan_results(results):
    """保存扫描结果"""
    cache_data = {
        'cache_time': datetime.now().isoformat(),
        'stocks': results
    }
    with open(SCAN_RESULTS_CACHE, 'w', encoding='utf-8') as f:
        json.dump(cache_data, f, ensure_ascii=False, indent=2)


def save_scan_status():
    """保存扫描状态"""
    with open(SCAN_STATUS_FILE, 'w', encoding='utf-8') as f:
        json.dump(scan_status, f, ensure_ascii=False, indent=2)


def calculate_bs_stats(results: List[Dict]) -> Dict:
    """计算买卖点统计"""
    buy_stats = {'1': 0, '2': 0, '3a': 0, '3b': 0}
    sell_stats = {'1': 0, '2s': 0, '3a': 0, '3b': 0}

    for stock in results:
        for signal in stock.get('signals', []):
            signal_type = signal.get('type', '')
            direction = signal.get('direction', '')

            if direction == '买入':
                if signal_type in buy_stats:
                    buy_stats[signal_type] = buy_stats.get(signal_type, 0) + 1
            else:
                # 卖出类型映射
                sell_key = signal_type if signal_type.startswith('2s') or signal_type.startswith('3') else '2s'
                if sell_key in sell_stats:
                    sell_stats[sell_key] = sell_stats.get(sell_key, 0) + 1

    return {
        'buy': buy_stats,
        'sell': sell_stats,
        'heat': {
            'volume': '8,632亿',
            'limit_up': 52,
            'limit_down': 12
        }
    }


# ============ 股票列表获取（独立实现，避免导入 scan_stocks） ============

def get_stock_list_cached(force_refresh: bool = False) -> List[str]:
    """
    获取A股代码列表（独立实现，支持缓存）

    不依赖 scan_stocks 模块，避免触发 ChanAnalyzer 的阻塞导入
    """
    # 检查缓存
    if not force_refresh and STOCK_LIST_CACHE_FILE.exists():
        try:
            with open(STOCK_LIST_CACHE_FILE, 'r', encoding='utf-8') as f:
                cache_data = json.load(f)
            cache_time = datetime.fromisoformat(cache_data.get('time', ''))
            if datetime.now() - cache_time < timedelta(days=7):
                return cache_data.get('stocks', [])
        except Exception:
            pass

    # 从 StockPool 获取（使用延迟导入）
    try:
        StockPool = import_stock_pool()
        pool = StockPool(force_refresh=force_refresh)
        stock_list = pool.get_stock_list()

        # 保存缓存
        cache_data = {
            'time': datetime.now().isoformat(),
            'stocks': stock_list,
            'count': len(stock_list)
        }
        with open(STOCK_LIST_CACHE_FILE, 'w', encoding='utf-8') as f:
            json.dump(cache_data, f, ensure_ascii=False, indent=2)

        return stock_list
    except Exception as e:
        print(f"获取股票列表失败: {e}")
        return []


# ============ 买卖点检查（独立实现） ============

def check_signals_in_analysis(analysis: Dict, buy_types: List[str], sell_types: List[str]) -> List[Dict]:
    """
    从分析结果中提取买卖点信号

    Args:
        analysis: ChanAnalyzer.get_analysis() 返回的结果
        buy_types: 要匹配的买点类型，如 ['1', '2', '3a', '3b']
        sell_types: 要匹配的卖点类型

    Returns:
        匹配的信号列表
    """
    signals = []

    # 检查单周期分析结果
    if not analysis.get('multi'):
        # 单周期结果，直接处理
        for signal in analysis.get('buy_signals', []):
            if signal.get('type') in buy_types:
                signals.append({
                    'type': signal.get('type'),
                    'direction': '买入',
                    'date': signal.get('date', ''),
                    'price': signal.get('price', 0)
                })

        for signal in analysis.get('sell_signals', []):
            if signal.get('type') in sell_types:
                signals.append({
                    'type': signal.get('type'),
                    'direction': '卖出',
                    'date': signal.get('date', ''),
                    'price': signal.get('price', 0)
                })

    return signals


# ============ 后台扫描任务 ============

async def background_scan_task(limit: int = 100, buy_types: List[str] = None):
    """
    后台扫描任务

    完全独立实现，不依赖 scan_stocks 模块
    """
    global scan_status

    try:
        scan_status["scanning"] = True
        scan_status["start_time"] = datetime.now().isoformat()
        scan_status["message"] = "正在获取股票列表..."
        save_scan_status()

        # 获取股票列表（随机采样）
        all_codes = get_stock_list_cached()
        stock_codes = all_codes if limit <= 0 else random.sample(all_codes, min(limit, len(all_codes)))
        if not stock_codes:
            scan_status["scanning"] = False
            scan_status["message"] = "获取股票列表失败"
            save_scan_status()
            return

        scan_status["total"] = len(stock_codes)
        scan_status["message"] = f"开始扫描 {len(stock_codes)} 只股票..."
        save_scan_status()

        results = []
        buy_types = buy_types or ['2', '3a', '3b']
        sell_types = ['1', '2s', '3a', '3b']

        # 延迟导入 StockPool（使用单例缓存）
        StockPool = import_stock_pool()
        pool = StockPool()

        for i, code in enumerate(stock_codes):
            try:
                # 延迟导入 ChanAnalyzer - 每次循环都重新导入以利用进程隔离
                # 由于是在后台任务中，这里不会阻塞 API 启动
                ChanAnalyzer = import_chan_analyzer()

                analyzer = ChanAnalyzer(code=code)
                analysis = analyzer.get_analysis()

                # 检查买卖点
                matched = check_signals_in_analysis(analysis, buy_types, sell_types)

                if matched:
                    info = pool.get_stock_info(code)

                    # 获取最新价格
                    # 多周期分析时，analyzer 会使用日线级别的 current_price
                    current_price = analysis.get('current_price', 0)

                    results.append({
                        'code': code,
                        'name': info.get('name', '') if info else '',
                        'signals': matched,
                        'current_price': current_price
                    })

                # 更新进度
                scan_status["progress"] = i + 1
                scan_status["found"] = len(results)

                # 每10只股票保存一次状态
                if (i + 1) % 10 == 0:
                    save_scan_status()

            except Exception as e:
                # 跳过有问题的股票，继续处理下一只
                pass

        # 保存结果
        save_scan_results(results)

        scan_status["scanning"] = False
        scan_status["message"] = f"扫描完成，找到 {len(results)} 只股票"
        scan_status["last_scan_time"] = datetime.now().isoformat()
        save_scan_status()

    except Exception as e:
        scan_status["scanning"] = False
        scan_status["message"] = f"扫描失败: {str(e)}"
        save_scan_status()


# ============ 买卖点扫描任务（多用户支持） ============

# 进程池配置 - 用于绕过GIL，支持真正的并发扫描
MAX_SCAN_WORKERS = max(2, multiprocessing.cpu_count() - 1)
scan_process_pool = None  # 延迟初始化

# 并发限制 - 限制同时运行的扫描任务数量
MAX_CONCURRENT_SCANS = int(os.getenv('MAX_CONCURRENT_SCANS', '5'))
active_scans_semaphore = asyncio.Semaphore(MAX_CONCURRENT_SCANS)

# 用户扫描状态 - 按用户ID隔离
# 结构: {user_id: {'buy': {...}, 'sell': {...}}}
user_scan_statuses: Dict[str, Dict[str, Dict]] = defaultdict(lambda: {
    'buy': {"scanning": False, "progress": 0, "total": 0, "found": 0,
            "start_time": None, "message": "未开始", "last_scan_time": None, "error": None},
    'sell': {"scanning": False, "progress": 0, "total": 0, "found": 0,
             "start_time": None, "message": "未开始", "last_scan_time": None, "error": None}
})
user_scan_locks: Dict[str, threading.Lock] = defaultdict(threading.Lock)



def get_scan_process_pool():
    """获取扫描进程池（延迟初始化）"""
    global scan_process_pool
    if scan_process_pool is None:
        from concurrent.futures import ProcessPoolExecutor
        scan_process_pool = ProcessPoolExecutor(max_workers=MAX_SCAN_WORKERS)
    return scan_process_pool


def get_user_scan_status(user_id: str, scan_type: str) -> Dict:
    """获取用户的扫描状态"""
    return user_scan_statuses[user_id][scan_type]


def update_user_scan_status(user_id: str, scan_type: str, **kwargs):
    """更新用户的扫描状态"""
    status = user_scan_statuses[user_id][scan_type]
    status.update(kwargs)
    # 保存到文件
    status_file = get_user_status_file(user_id, scan_type)
    with open(status_file, 'w', encoding='utf-8') as f:
        json.dump(status, f, ensure_ascii=False, indent=2)


# ============ 独立进程扫描函数（可在进程池中执行） ============

def _run_scan_in_process(stock_codes: List[str], buy_types: List[str],
                         sell_types: List[str], scan_type: str,
                         user_id: str, user_data_dir: str,
                         industries: List[str] = None,
                         areas: List[str] = None,
                         exclude_st: bool = True) -> Dict:
    """
    在独立进程中执行的扫描函数

    注意：这个函数必须在模块级别定义，以便能被pickle序列化

    Args:
        stock_codes: 股票代码列表
        buy_types: 买点类型列表
        sell_types: 卖点类型列表
        scan_type: 'buy' 或 'sell'
        user_id: 用户ID
        user_data_dir: 用户数据目录路径
        industries: 行业筛选列表
        areas: 地区筛选列表
        exclude_st: 是否排除ST股票

    Returns:
        扫描结果字典
    """
    import sys
    from pathlib import Path
    import json
    from datetime import datetime

    # 添加项目路径
    user_data_path = Path(user_data_dir)

    # 初始化结果
    result = {
        'success': False,
        'stocks': [],
        'error': None,
        'total': len(stock_codes),
        'found': 0
    }

    try:
        # 延迟导入 - 避免在进程池中导入父模块的问题
        sys.path.insert(0, str(Path(__file__).parent.parent))

        # 导入扫描模块
        import scan_stocks_cache

        # 创建进度回调（保存到临时文件用于主进程读取）
        status_file = user_data_path / f"{scan_type}_status_{user_id}.json"

        def progress_callback(current, total, found):
            progress_data = {
                "scanning": True,
                "progress": current,
                "total": total,
                "found": found,
                "message": f"扫描中 {current}/{total}",
                "start_time": datetime.now().isoformat()
            }
            with open(status_file, 'w', encoding='utf-8') as f:
                json.dump(progress_data, f, ensure_ascii=False, indent=2)

        # 执行扫描
        results = scan_stocks_cache.scan_stocks(
            stock_codes=stock_codes,
            buy_types=buy_types,
            sell_types=sell_types,
            verbose=False,
            progress_callback=progress_callback,
            industries=industries,
            areas=areas,
            exclude_st=exclude_st,
        )

        # 获取股票信息
        result_codes = [r['code'] for r in results]
        stock_info = scan_stocks_cache.get_stock_info_bulk(result_codes)

        # 组装结果
        formatted_results = []
        for r in results:
            info = stock_info.get(r['code'], {})
            signals = r.get('signals', [])
            latest_signal = None
            if signals:
                sorted_signals = sorted(signals, key=lambda x: x['date'], reverse=True)
                latest_signal = sorted_signals[0]

            formatted_results.append({
                'code': r['code'],
                'name': info.get('name', ''),
                'current_price': r.get('latest_price', 0),
                'change_pct': r.get('change_pct', 0),
                'signals': signals,
                'latest_signal': latest_signal
            })

        result['success'] = True
        result['stocks'] = formatted_results
        result['found'] = len(formatted_results)

    except Exception as e:
        import traceback
        result['error'] = str(e)
        result['traceback'] = traceback.format_exc()

    return result


# ============ 多用户后台扫描任务 ============

SCAN_TYPE_LABELS = {'buy': '买点', 'sell': '卖点'}


async def multi_user_scan_task(
    scan_type: str,
    user_id: str,
    types: List[str],
    limit: int,
    stock_codes: List[str] = None,
    industries: List[str] = None,
    areas: List[str] = None,
    exclude_st: bool = True,
):
    """
    多用户扫描任务（买点/卖点统一）

    Args:
        scan_type: 'buy' 或 'sell'
        user_id: 用户ID
        types: 买卖点类型列表
        limit: 扫描数量限制
        stock_codes: 指定股票代码列表（可选）
        industries: 行业筛选（可选）
        areas: 地区筛选（可选）
        exclude_st: 是否排除ST股票
    """
    loop = asyncio.get_event_loop()
    pool = get_scan_process_pool()
    label = SCAN_TYPE_LABELS[scan_type]

    # 买点/卖点对应的参数位置
    buy_types = types if scan_type == 'buy' else []
    sell_types = types if scan_type == 'sell' else []

    try:
        update_user_scan_status(user_id, scan_type,
            scanning=True, error=None, progress=0,
            start_time=datetime.now().isoformat(),
            message="正在获取股票列表..."
        )

        try:
            if stock_codes:
                codes_to_scan = stock_codes
            else:
                all_stock_codes = scan_stocks_cache.get_stock_list_from_db()
                if limit <= 0:
                    codes_to_scan = all_stock_codes
                else:
                    codes_to_scan = random.sample(all_stock_codes, min(limit, len(all_stock_codes)))
        except FileNotFoundError as e:
            update_user_scan_status(user_id, scan_type,
                scanning=False, error=f"数据库文件不存在: {str(e)}",
                message="数据库文件不存在，请先创建数据库"
            )
            return

        if not codes_to_scan:
            update_user_scan_status(user_id, scan_type,
                scanning=False, error="股票列表为空",
                message="未找到可扫描的股票"
            )
            return

        update_user_scan_status(user_id, scan_type,
            total=len(codes_to_scan),
            message=f"开始扫描 {len(codes_to_scan)} 只股票..."
        )

        result = await loop.run_in_executor(
            pool,
            _run_scan_in_process,
            codes_to_scan, buy_types, sell_types, scan_type, user_id,
            str(Path(__file__).parent / 'users'),
            industries, areas, exclude_st
        )

        if result['success']:
            cache_file = get_user_cache_file(user_id, scan_type)
            save_scan_results_cache(cache_file, result['stocks'])

            update_user_scan_status(user_id, scan_type,
                scanning=False,
                progress=result['total'],
                found=result['found'],
                message=f"{label}扫描完成，找到 {result['found']} 只股票",
                last_scan_time=datetime.now().isoformat()
            )
        else:
            update_user_scan_status(user_id, scan_type,
                scanning=False,
                error=result.get('error', '未知错误'),
                message=f"扫描失败: {result.get('error', '未知错误')}"
            )

    except Exception as e:
        import traceback
        traceback.print_exc()
        update_user_scan_status(user_id, scan_type,
            scanning=False,
            error=str(e),
            message=f"扫描失败: {str(e)}"
        )


async def multi_user_buy_scan_task(user_id, types, limit, stock_codes=None,
                                    industries=None, areas=None, exclude_st=True):
    """买点扫描 - 委托给统一函数"""
    await multi_user_scan_task('buy', user_id, types, limit,
                               stock_codes, industries, areas, exclude_st)


async def multi_user_sell_scan_task(user_id, types, limit, stock_codes=None,
                                     industries=None, areas=None, exclude_st=True):
    """卖点扫描 - 委托给统一函数"""
    await multi_user_scan_task('sell', user_id, types, limit,
                               stock_codes, industries, areas, exclude_st)


def save_scan_results_cache(cache_file: Path, results: List[Dict]):
    """保存扫描结果到指定缓存文件"""
    cache_data = {
        'cache_time': datetime.now().isoformat(),
        'stocks': results
    }
    with open(cache_file, 'w', encoding='utf-8') as f:
        json.dump(cache_data, f, ensure_ascii=False, indent=2)


def load_scan_results_cache(cache_file: Path) -> Dict:
    """从指定缓存文件加载扫描结果"""
    if cache_file.exists():
        try:
            with open(cache_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"加载缓存失败 {cache_file}: {e}")
    return {'cache_time': None, 'stocks': []}




# ============ API 接口 ============

class ScanRequest(BaseModel):
    """扫描请求"""
    buy_types: List[str] = ["2", "3a", "3b"]
    limit: int = 100


class BuyScanRequest(BaseModel):
    """买点扫描请求"""
    types: List[str] = ["1", "2", "3a", "3b"]  # 买点类型
    limit: int = 100
    # 新增筛选参数
    stock_codes: Optional[List[str]] = None   # 指定股票代码列表（个股模式）
    industries: Optional[List[str]] = None    # 行业筛选，如 ["电子", "计算机"]
    areas: Optional[List[str]] = None         # 地区筛选，如 ["深圳", "上海"]
    exclude_st: bool = True                   # 是否排除ST股票


class SellScanRequest(BaseModel):
    """卖点扫描请求"""
    types: List[str] = ["2s"]  # 卖点类型
    limit: int = 100
    # 新增筛选参数
    stock_codes: Optional[List[str]] = None   # 指定股票代码列表
    industries: Optional[List[str]] = None    # 行业筛选
    areas: Optional[List[str]] = None         # 地区筛选
    exclude_st: bool = True                   # 是否排除ST股票


class HotScanRequest(BaseModel):
    """热门股票扫描请求"""
    types: List[str] = ["1", "2", "3a", "3b"]  # 买点类型
    rank_type: str = "top_gainers"              # 排名类型
    top_n: int = 200                           # 股票数量


@app.post("/api/scan/start")
async def start_scan(request: ScanRequest, background_tasks: BackgroundTasks):
    """启动扫描任务"""
    if scan_status["scanning"]:
        return {"message": "扫描任务正在进行中", "status": "running"}

    # 在后台执行扫描
    background_tasks.add_task(background_scan_task, request.limit, request.buy_types)

    return {"message": "扫描任务已启动", "status": "started"}


@app.get("/api/scan/status")
async def get_scan_status_api():
    """获取扫描状态"""
    return scan_status


# ============ 买卖点扫描 API 端点（多用户支持） ============

@app.post("/api/scan/buy/start")
async def start_buy_scan(
    request: BuyScanRequest,
    user_id: str = Depends(get_current_user)
):
    """
    启动买点扫描任务（多用户支持）

    每个用户的扫描任务独立执行，结果隔离存储
    """
    # 审核校验（未通过审核直接 403，不进入 busy/并发检查）
    with get_db() as db:
        assert_approved(db, user_id)

    # 检查用户是否已有正在进行的扫描
    user_status = get_user_scan_status(user_id, 'buy')
    if user_status.get('scanning', False):
        return {"message": "您有买点扫描任务正在进行中", "status": "running"}

    # 检查并发限制
    if active_scans_semaphore.locked():
        # 获取当前活跃任务数
        active_count = MAX_CONCURRENT_SCANS - active_scans_semaphore._value
        return {
            "message": f"系统繁忙，当前有 {active_count}/{MAX_CONCURRENT_SCANS} 扫描任务正在运行",
            "status": "busy"
        }

    # 启动异步任务
    asyncio.create_task(multi_user_buy_scan_task(
        user_id, request.types, request.limit,
        request.stock_codes, request.industries, request.areas,
        request.exclude_st
    ))

    return {"message": "买点扫描任务已启动", "status": "started", "user_id": user_id}


@app.post("/api/scan/sell/start")
async def start_sell_scan(
    request: SellScanRequest,
    user_id: str = Depends(get_current_user)
):
    """
    启动卖点扫描任务（多用户支持）
    """
    # 审核校验（未通过审核直接 403，不进入 busy/并发检查）
    with get_db() as db:
        assert_approved(db, user_id)

    # 检查用户是否已有正在进行的扫描
    user_status = get_user_scan_status(user_id, 'sell')
    if user_status.get('scanning', False):
        return {"message": "您有卖点扫描任务正在进行中", "status": "running"}

    # 检查并发限制
    if active_scans_semaphore.locked():
        active_count = MAX_CONCURRENT_SCANS - active_scans_semaphore._value
        return {
            "message": f"系统繁忙，当前有 {active_count}/{MAX_CONCURRENT_SCANS} 扫描任务正在运行",
            "status": "busy"
        }

    # 启动异步任务
    asyncio.create_task(multi_user_sell_scan_task(
        user_id, request.types, request.limit,
        request.stock_codes, request.industries, request.areas,
        request.exclude_st
    ))

    return {"message": "卖点扫描任务已启动", "status": "started", "user_id": user_id}


@app.get("/api/scan/buy/results")
async def get_buy_scan_results(user_id: str = Depends(get_current_user)):
    """
    获取买点扫描结果（多用户支持）

    每个用户只看到自己的扫描结果
    """
    cache_file = get_user_cache_file(user_id, 'buy')
    data = load_scan_results_cache(cache_file)
    return data


@app.get("/api/scan/sell/results")
async def get_sell_scan_results(user_id: str = Depends(get_current_user)):
    """
    获取卖点扫描结果（多用户支持）
    """
    cache_file = get_user_cache_file(user_id, 'sell')
    data = load_scan_results_cache(cache_file)
    return data


@app.get("/api/scan/buy/status")
async def get_buy_scan_status(user_id: str = Depends(get_current_user)):
    """
    获取买点扫描状态（多用户支持）

    每个用户只看到自己的扫描状态
    """
    # 从文件读取最新状态
    status_file = get_user_status_file(user_id, 'buy')
    if status_file.exists():
        try:
            with open(status_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            pass
    # 返回内存中的状态
    return get_user_scan_status(user_id, 'buy')


@app.get("/api/scan/sell/status")
async def get_sell_scan_status(user_id: str = Depends(get_current_user)):
    """
    获取卖点扫描状态（多用户支持）
    """
    # 从文件读取最新状态
    status_file = get_user_status_file(user_id, 'sell')
    if status_file.exists():
        try:
            with open(status_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except:
            pass
    # 返回内存中的状态
    return get_user_scan_status(user_id, 'sell')


@app.get("/api/stock/list")
async def get_stock_list_api(limit: int = 100):
    """获取股票列表"""
    try:
        StockPool = import_stock_pool()
        pool = StockPool()
        stock_list = pool.get_stock_list()[:limit]

        result = []
        for code in stock_list:
            info = pool.get_stock_info(code)
            if info:
                result.append({
                    "code": code,
                    "name": info.get("name", ""),
                    "industry": info.get("industry", ""),
                    "area": info.get("area", "")
                })

        return {"stocks": result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/stock/hot")
async def get_hot_stocks_api(rank_type: str = 'top_gainers', top_n: int = 200):
    """
    获取热门股票

    Args:
        rank_type: 排名类型 (top_gainers/top_losers/top_volume/top_amount/top_turnover/dragon_tiger)
        top_n: 返回前N只（默认200，最大200）
    """
    top_n = min(max(top_n, 1), 200)
    try:
        hot_mod = importlib.import_module('ChanAnalyzer.hot_stocks')
        stocks = hot_mod.get_hot_stocks(rank_type=rank_type, top_n=top_n)
        return {"stocks": stocks, "count": len(stocks)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/scan/hot/start")
async def start_hot_scan(
    request: HotScanRequest,
    user_id: str = Depends(get_current_user)
):
    """
    启动热门股票扫描

    先按排名类型获取热门股票，然后对这些股票执行买点扫描。
    登录即可用，无审核限制（拉取排行榜，无 AI/缠论计算成本）。
    """
    user_status = get_user_scan_status(user_id, 'buy')
    if user_status.get('scanning', False):
        return {"message": "您有扫描任务正在进行中", "status": "running"}

    if active_scans_semaphore.locked():
        active_count = MAX_CONCURRENT_SCANS - active_scans_semaphore._value
        return {"message": f"系统繁忙，当前有 {active_count}/{MAX_CONCURRENT_SCANS} 扫描任务正在运行", "status": "busy"}

    asyncio.create_task(multi_user_hot_scan_task(
        user_id, request.types, request.rank_type, request.top_n
    ))

    return {"message": "热门股票扫描任务已启动", "status": "started", "user_id": user_id}


async def multi_user_hot_scan_task(
    user_id: str,
    types: List[str],
    rank_type: str = 'top_gainers',
    top_n: int = 200,
):
    """
    多用户热门股票扫描任务

    按排名类型获取热门股票，然后对这些股票执行扫描
    """
    loop = asyncio.get_event_loop()
    pool = get_scan_process_pool()

    try:
        update_user_scan_status(user_id, 'buy',
            scanning=True, error=None, progress=0,
            start_time=datetime.now().isoformat(),
            message="正在获取热门股票列表..."
        )

        # 获取热门股票
        try:
            hot_mod = importlib.import_module('ChanAnalyzer.hot_stocks')
            hot_stocks = hot_mod.get_hot_stocks(rank_type=rank_type, top_n=max(top_n, 20))
            codes_to_scan = [s['code'] for s in hot_stocks]
        except Exception as e:
            update_user_scan_status(user_id, 'buy',
                scanning=False, error=f"获取热门股票失败: {str(e)}",
                message=f"获取热门股票失败: {str(e)}"
            )
            return

        if not codes_to_scan:
            update_user_scan_status(user_id, 'buy',
                scanning=False, error="未获取到热门股票",
                message="未获取到热门股票"
            )
            return

        update_user_scan_status(user_id, 'buy',
            total=len(codes_to_scan),
            message=f"开始扫描 {len(codes_to_scan)} 只热门股票..."
        )

        # 在进程池中执行扫描
        result = await loop.run_in_executor(
            pool,
            _run_scan_in_process,
            codes_to_scan, types, [], 'buy', user_id,
            str(Path(__file__).parent / 'users'),
            None, None, True
        )

        # 保存结果
        if result['success']:
            cache_file = get_user_cache_file(user_id, 'buy')
            save_scan_results_cache(cache_file, result['stocks'])

            update_user_scan_status(user_id, 'buy',
                scanning=False,
                progress=result['total'],
                found=result['found'],
                message=f"热门股票扫描完成，找到 {result['found']} 只股票有买点",
                last_scan_time=datetime.now().isoformat()
            )
        else:
            update_user_scan_status(user_id, 'buy',
                scanning=False,
                error=result.get('error', '未知错误'),
                message=f"扫描失败: {result.get('error', '未知错误')}"
            )

    except Exception as e:
        import traceback
        traceback.print_exc()
        update_user_scan_status(user_id, 'buy',
            scanning=False, error=str(e),
            message=f"扫描失败: {str(e)}"
        )

@app.get("/api/industries")
async def get_industries():
    """获取所有行业及其股票数量"""
    try:
        import sqlite3
        db_path = Path(__file__).parent.parent / "chan.db"
        if not db_path.exists():
            return {"industries": []}

        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT industry, COUNT(*) as count
            FROM stock_info
            WHERE industry IS NOT NULL AND industry != ''
            GROUP BY industry
            ORDER BY count DESC
        """)
        industries = [{"name": row[0], "count": row[1]} for row in cursor.fetchall()]
        conn.close()

        return {"industries": industries}
    except Exception as e:
        print(f"获取行业列表失败: {e}")
        return {"industries": [], "error": str(e)}


@app.get("/api/areas")
async def get_areas():
    """获取所有地区及其股票数量"""
    try:
        import sqlite3
        db_path = Path(__file__).parent.parent / "chan.db"
        if not db_path.exists():
            return {"areas": []}

        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT area, COUNT(*) as count
            FROM stock_info
            WHERE area IS NOT NULL AND area != ''
            GROUP BY area
            ORDER BY count DESC
        """)
        areas = [{"name": row[0], "count": row[1]} for row in cursor.fetchall()]
        conn.close()

        return {"areas": areas}
    except Exception as e:
        print(f"获取地区列表失败: {e}")
        return {"areas": [], "error": str(e)}


@app.get("/api/stock/{code}/signals")
async def get_stock_signals(code: str, user_id: int = Depends(get_current_user)):
    """获取指定股票的买卖点摘要（使用 ChanAnalyzer 单日线分析）

    支持股票代码或名称输入（模糊匹配）。登录即可用，无审核/次数限制。
    """
    # 解析股票代码/名称
    resolved_code, resolved_name, success = resolve_stock_code(code)
    if not success:
        return {
            "code": code,
            "current_price": 0,
            "latest_buy": None,
            "latest_sell": None,
            "error": f"未找到股票: {code}"
        }

    # 使用解析后的代码
    code = resolved_code

    try:
        # 使用 ChanAnalyzer 单日线进行分析（确保买卖点检测结果一致）
        ChanAnalyzer = import_chan_analyzer()
        analyzer = ChanAnalyzer(code=code)
        analysis = analyzer.get_analysis()

        # 从分析结果中提取买卖点
        all_signals = analysis.get('buy_signals', []) + analysis.get('sell_signals', [])

        # 按日期排序
        all_signals.sort(key=lambda s: s.get('date', ''), reverse=True)

        # 找到最新的买点和卖点
        latest_buy = None
        latest_sell = None
        for signal in all_signals:
            if signal.get('is_buy') and latest_buy is None:
                latest_buy = {
                    "type": signal['type'],
                    "is_buy": True,
                    "date": signal['date'],
                    "price": signal['price']
                }
            elif not signal.get('is_buy') and latest_sell is None:
                latest_sell = {
                    "type": signal['type'],
                    "is_buy": False,
                    "date": signal['date'],
                    "price": signal['price']
                }
            if latest_buy and latest_sell:
                break

        # 获取最新价格
        current_price = analysis.get('current_price', 0)

        # 从数据库获取涨跌幅
        change_pct = None
        price_info = scan_stocks_cache.get_latest_price_from_db(code)
        if price_info:
            change_pct = price_info.get('change_pct')

        return {
            "code": code,
            "name": resolved_name,
            "current_price": current_price,
            "change_pct": change_pct,
            "latest_buy": latest_buy,
            "latest_sell": latest_sell
        }
    except Exception as e:
        import traceback
        error_detail = f"{str(e)}\n{traceback.format_exc()}"
        print(f"[get_stock_signals] {code} 分析失败: {error_detail}")
        # 返回空数据而不是抛出错误
        return {
            "code": code,
            "name": resolved_name,
            "current_price": 0,
            "change_pct": None,
            "latest_buy": None,
            "latest_sell": None,
            "error": str(e)
        }


@app.get("/api/stock/resolve")
async def resolve_stock(q: str = "", user_id: int = Depends(get_current_user)):
    """代码/名称 -> 标准代码+名称(轻量,供 TV 图表入口等前端使用)
    A股优先;未命中再匹配 OKX 白名单币(输入 btc / BTC-USDT 直达)"""
    resolved_code, resolved_name, success = resolve_stock_code(q)
    if success:
        return {"code": resolved_code, "name": resolved_name, "market": "a"}
    # OKX 币: 精确 instId 或 base 简名匹配(如 btc -> BTC-USDT);受 ENABLE_CRYPTO 开关控制
    from ChanAnalyzer.binance_cache import _whitelist, crypto_enabled_for_role
    with get_db() as db:
        user = get_user_by_id(db, user_id)
    if not crypto_enabled_for_role(user.role if user else "user"):
        return {"error": f"未找到股票: {q}"}
    uq = q.strip().upper()
    uq = q.strip().upper()
    for inst in sorted(_whitelist()):
        if uq == inst or uq == inst.split("-")[0]:
            from ChanAnalyzer.binance_cache import crypto_source_label
            return {"code": inst, "name": inst.split("-")[0], "market": "binance",
                    "source": crypto_source_label()}
    return {"error": f"未找到股票: {q}"}


def _recent_kline_table(market: str, code: str, kl_type: str, limit: int = 20) -> str:
    """查库取最近 N 根K线生成 Markdown 表格(时间/OHLC/成交量/MA5/MA10),
    拼进分析师上下文——缠论结构数据之外补充原始行情与均线状态。失败返回空串(不阻断分析)。"""
    try:
        from ChanAnalyzer.database import KLineData as _K
        with get_db() as db:
            rows = (db.query(_K).filter(_K.market == market, _K.code == code,
                                        _K.kl_type == kl_type)
                    .order_by(_K.timestamp.desc()).limit(limit + 10).all())
        if not rows:
            return ""
        rows = rows[::-1]  # 升序(旧->新)
        closes = [r.close for r in rows]

        def _fmt(v):
            if v is None:
                return "-"
            return f"{v:.2f}" if abs(v) >= 1 else f"{v:.6g}"

        lines = ["| 时间 | 开盘 | 最高 | 最低 | 收盘 | 成交量 | MA5 | MA10 |",
                 "|:---:|---:|---:|---:|---:|---:|---:|---:|"]
        for i, r in enumerate(rows):
            ma5 = _fmt(sum(closes[i - 4:i + 1]) / 5) if i >= 4 else "-"
            ma10 = _fmt(sum(closes[i - 9:i + 1]) / 10) if i >= 9 else "-"
            dt = r.date if len(r.date) <= 16 else r.date[:16]
            lines.append(f"| {dt} | {_fmt(r.open)} | {_fmt(r.high)} | {_fmt(r.low)} | "
                         f"{_fmt(r.close)} | {_fmt(r.volume)} | {ma5} | {ma10} |")
        return "\n".join(lines)
    except Exception as e:
        print(f"[kline_table] 生成K线上下文失败(跳过): {e}")
        return ""


def _save_ai_record(user_id, market, code, name, kl_type, status,
                    a_text="", b_text="", d_text="", models="", duration=0.0):
    """AI 分析结果落库(回溯复盘)。失败只打日志,绝不影响分析流程。"""
    try:
        from ChanAnalyzer.database import AIAnalysisRecord
        with get_db() as db:
            db.add(AIAnalysisRecord(
                user_id=user_id, market=market, code=code, name=name or code,
                kl_type=kl_type, status=status,
                analyst_a_text=a_text or None, analyst_b_text=b_text or None,
                decision_text=d_text or None, models=models or None,
                duration=round(duration, 1),
            ))
            db.commit()
    except Exception as e:
        print(f"[ai_record] 落库失败(不影响分析): {e}")


def get_stock_name_by_code(code: str) -> str:
    """根据股票代码获取股票名称"""
    try:
        import sqlite3
        db_path = Path(__file__).parent.parent / "chan.db"
        if not db_path.exists():
            return ""

        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM stock_info WHERE code = ?", (code,))
        result = cursor.fetchone()
        conn.close()

        return result[0] if result else ""
    except:
        return ""


def get_stock_code_by_name(name: str) -> tuple:
    """
    根据股票名称模糊查找股票代码

    Args:
        name: 股票名称或代码（支持模糊匹配）

    Returns:
        (code, full_name) 股票代码和完整名称，未找到返回 (None, None)
    """
    try:
        import sqlite3
        db_path = Path(__file__).parent.parent / "chan.db"
        if not db_path.exists():
            return None, None

        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # 1. 先尝试精确匹配代码
        if name.isdigit():
            cursor.execute("SELECT code, name FROM stock_info WHERE code = ?", (name,))
            result = cursor.fetchone()
            if result:
                conn.close()
                return result[0], result[1]

        # 2. 模糊匹配名称
        cursor.execute(
            "SELECT code, name FROM stock_info WHERE name LIKE ? ORDER BY LENGTH(name) ASC LIMIT 1",
            (f"%{name}%",)
        )
        result = cursor.fetchone()
        conn.close()

        return (result[0], result[1]) if result else (None, None)
    except Exception as e:
        print(f"股票名称查找失败: {e}")
        return None, None


def resolve_stock_code(input_str: str) -> tuple:
    """
    解析股票输入，支持代码或名称

    Args:
        input_str: 股票代码或名称

    Returns:
        (code, name, is_resolved) 代码、名称、是否解析成功
    """
    input_str = input_str.strip()

    # 如果是纯数字，直接作为代码
    if input_str.isdigit():
        # 补全6位代码
        code = input_str.zfill(6)
        name = get_stock_name_by_code(code)
        return code, name, True

    # 否则作为名称查找
    code, name = get_stock_code_by_name(input_str)
    if code:
        return code, name, True

    return None, None, False


# ============ 个股分析接口 ============

class AnalyzeRequest(BaseModel):
    """分析请求"""
    code: str
    temperatures: Optional[Dict[str, float]] = None
    period: Optional[str] = None  # 分析周期(仅币生效): 1M/5M/15M/30M/60M/4H/DAY/WEEK


# 币分析周期: 请求字符串 -> 缠论引擎枚举
_OKX_PERIOD_ENUM = None  # 延迟初始化(需等 sys.path 就绪)


def _okx_period_enum_map() -> dict:
    global _OKX_PERIOD_ENUM
    if _OKX_PERIOD_ENUM is None:
        from Common.CEnum import KL_TYPE
        _OKX_PERIOD_ENUM = {
            "1M": KL_TYPE.K_1M, "5M": KL_TYPE.K_5M, "15M": KL_TYPE.K_15M,
            "30M": KL_TYPE.K_30M, "60M": KL_TYPE.K_60M, "4H": KL_TYPE.K_4H,
            "DAY": KL_TYPE.K_DAY, "WEEK": KL_TYPE.K_WEEK,
        }
    return _OKX_PERIOD_ENUM


_PERIOD_CN = {"1M": "1分钟", "5M": "5分钟", "15M": "15分钟", "30M": "30分钟",
              "60M": "60分钟", "4H": "4小时", "DAY": "日线", "WEEK": "周线"}


async def stream_analyze_stock(code: str, temperatures: Dict[str, float] = None,
                               user_id: Optional[int] = None, charged: bool = False,
                               period: Optional[str] = None):
    """
    流式输出分析结果 (SSE) - 纯异步实现

    使用 AsyncOpenAI 异步客户端，彻底避免 ThreadPoolExecutor 阻塞事件循环的问题。
    客户端断开后，后台任务会被自动取消，API 调用立即终止。

    Args:
        code: 股票代码或名称（支持模糊匹配）
        temperatures: 温度配置 {analyst_a: 0.3, analyst_b: 0.6, decision_maker: 0.3}
        user_id: 调用者 id（用于失败返还次数）
        charged: 本次是否已预扣次数（admin 未扣则不返还）
        period: 分析周期(仅币生效,非法值回退日线;A股固定日线)
    """
    import time
    tasks: List[asyncio.Task] = []

    try:
        # 0. 解析股票代码/名称(A股优先;未命中匹配 OKX 白名单币,受 ENABLE_CRYPTO 开关控制)
        market = "a"
        resolved_code, resolved_name, success = resolve_stock_code(code)
        if not success:
            from ChanAnalyzer.binance_cache import _whitelist, ensure_binance, crypto_enabled_for_role
            crypto_ok = False
            if user_id is not None:
                with get_db() as db:
                    user = get_user_by_id(db, user_id)
                crypto_ok = crypto_enabled_for_role(user.role if user else "user")
            if not crypto_ok:
                yield f"data: {json.dumps({'event': 'error', 'message': '加密货币功能未开放'})}\n\n"
                yield f"data: {json.dumps({'event': 'complete', 'status': 'error'})}\n\n"
                return
            uq = code.strip().upper()
            okx_code = next((inst for inst in sorted(_whitelist())
                             if uq == inst or uq == inst.split("-")[0]), None)
            if okx_code is None:
                yield f"data: {json.dumps({'event': 'error', 'message': f'未找到股票: {code}'})}\n\n"
                return
            market, code, resolved_name = "binance", okx_code, okx_code.split("-")[0]

        code = resolved_code if market == "a" else code
        stock_display_name = f"{resolved_name} ({code})" if resolved_name else code

        # 周期: 仅币生效(白名单校验,非法回退日线);A股固定日线
        kl_period = "DAY"
        if market == "binance":
            req_period = (period or "DAY").strip().upper()
            kl_period = req_period if req_period in _okx_period_enum_map() else "DAY"

        meta_payload = {'event': 'meta', 'market': market, 'code': code,
                        'name': resolved_name or code, 'period': kl_period,
                        'period_cn': _PERIOD_CN[kl_period]}
        if market == "binance":
            from ChanAnalyzer.binance_cache import crypto_source_label
            meta_payload['source'] = crypto_source_label()
        yield f"data: {json.dumps(meta_payload)}\n\n"

        # 1. 获取缠论分析数据(币: 按所选周期按需拉取+新鲜度兜底——只调 ensure_binance
        #    的话已有缓存永不刷新,AI 会基于旧数据分析;首拉/增量都是网络IO,放线程池)
        if market == "binance":
            from starlette.concurrency import run_in_threadpool
            from ChanAnalyzer.database import KLineData
            from ChanAnalyzer.binance_cache import BINANCE_MARKET, ensure_binance_fresh

            def _ensure_binance_period():
                ensure_binance(code, kl_period)
                with get_db() as db:
                    last = (
                        db.query(KLineData.timestamp)
                        .filter(KLineData.market == BINANCE_MARKET, KLineData.code == code,
                                KLineData.kl_type == kl_period)
                        .order_by(KLineData.timestamp.desc())
                        .first()
                    )
                if last and last[0]:
                    ensure_binance_fresh(code, kl_period, last[0])

            await run_in_threadpool(_ensure_binance_period)
        ChanAnalyzer = import_chan_analyzer()
        analyzer = ChanAnalyzer(code=code, levels=[_okx_period_enum_map()[kl_period]])
        analysis = analyzer.get_analysis()

        # 2. 获取资金流向(A股专属,币跳过)
        money_flow = None
        if market == "a":
            try:
                sector_flow = import_sector_flow()
                money_flow = sector_flow.get_stock_money_flow(code, days=5)
            except Exception as e:
                print(f"资金流向获取失败: {e}")

        # 2.5 获取实时行情（仅A股交易时段;币跳过）
        realtime_quote = None
        if market == "a":
            try:
                from ChanAnalyzer.realtime_quote import get_realtime_quote
                realtime_quote = get_realtime_quote(code)
            except Exception as e:
                print(f"实时行情获取失败: {e}")

        # 3. 创建多AI分析器
        MultiAIAnalyzer = import_multi_ai_analyzer()
        ai_analyzer = MultiAIAnalyzer()

        # 4. 格式化分析数据(缠论结构 + 原始K线/均线上下文——后者为原始行情补充)
        analysis_data = ai_analyzer.format_analysis_data(analysis, money_flow, realtime_quote)
        kline_tbl = _recent_kline_table(market, code, kl_period)
        if kline_tbl:
            analysis_data += ("\n\n## 最近原始K线与均线\n"
                              "按时间升序,MA5/MA10 为收盘价均线(供辅助判断动能与短期趋势)。\n\n"
                              + kline_tbl)

        # 获取温度配置
        temp_a = temperatures.get('analyst_a', 0.3) if temperatures else 0.3
        temp_b = temperatures.get('analyst_b', 0.6) if temperatures else 0.6
        temp_d = temperatures.get('decision_maker', 0.3) if temperatures else 0.3

        # 加载提示词模块
        from ChanAnalyzer.prompts.analyst import get_analyst_system_prompt, get_analyst_user_prompt
        from ChanAnalyzer.prompts.decision_maker import get_decision_maker_system_prompt, get_decision_maker_user_prompt

        # 获取分析师模型列表
        models = ai_analyzer.config['analysts']['models']

        # ========== 阶段1：并行流式调用分析师A、B ==========
        chunk_queue = asyncio.Queue()
        analyst_opinions = {0: "", 1: ""}

        async def run_analyst_stream(analyst_id: int, temperature: float):
            """流式调用分析师，将 chunk 放入队列"""
            try:
                system_prompt = get_analyst_system_prompt(market)
                user_prompt = get_analyst_user_prompt(analysis_data, analyst_id + 1, market)
                response = await ai_analyzer.async_client.chat.completions.create(
                    model=models[analyst_id] if analyst_id < len(models) else models[-1],
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    temperature=temperature,
                    max_tokens=ai_analyzer.config['analysts']['max_tokens'],
                    stream=True,
                )
                async for chunk in response:
                    if chunk.choices and chunk.choices[0].delta.content:
                        content = chunk.choices[0].delta.content
                        analyst_opinions[analyst_id] += content
                        await chunk_queue.put(('analyst_chunk', analyst_id, content))
                await chunk_queue.put(('analyst_done', analyst_id, analyst_opinions[analyst_id]))
            except asyncio.CancelledError:
                raise  # 重新抛出，确保 asyncio 正确清理
            except Exception as e:
                await chunk_queue.put(('analyst_error', analyst_id, str(e)))

        yield f"data: {json.dumps({'event': 'analyst_start', 'analyst_id': 0, 'analyst_name': '分析师A'})}\n\n"
        yield f"data: {json.dumps({'event': 'analyst_start', 'analyst_id': 1, 'analyst_name': '分析师B'})}\n\n"

        start_time = time.time()

        task_a = asyncio.create_task(run_analyst_stream(0, temp_a))
        task_b = asyncio.create_task(run_analyst_stream(1, temp_b))
        tasks.extend([task_a, task_b])

        done_count = 0
        while done_count < 2:
            msg_type, analyst_id, content = await chunk_queue.get()
            if msg_type == 'analyst_chunk':
                yield f"data: {json.dumps({'event': 'analyst_chunk', 'analyst_id': analyst_id, 'content': content})}\n\n"
            elif msg_type == 'analyst_done':
                done_count += 1
                yield f"data: {json.dumps({'event': 'analyst_done', 'analyst_id': analyst_id, 'opinion': content})}\n\n"
            elif msg_type == 'analyst_error':
                done_count += 1
                yield f"data: {json.dumps({'event': 'error', 'message': f'分析师{analyst_id + 1}分析失败: {content}'})}\n\n"

        analyst_time = time.time() - start_time

        # 等待分析师任务完成（正常流程下已经完成）
        await asyncio.gather(task_a, task_b, return_exceptions=True)
        tasks.clear()

        # 两位分析师都失败时，拿空意见调决策者没有意义，直接结束；
        # 服务端失败不该由用户买单，回退本次预扣的次数（客户端断开走不到这里，不返还）
        if not analyst_opinions[0] and not analyst_opinions[1]:
            if charged and user_id is not None:
                try:
                    with get_db() as db:
                        refund_ai_usage(db, user_id)
                except Exception as e:
                    print(f"[refund] 回退 AI 次数失败: {e}")
            yield f"data: {json.dumps({'event': 'error', 'message': '两位分析师均分析失败，请稍后重试'})}\n\n"
            _save_ai_record(user_id, market, code, resolved_name, kl_period,
                            status='failed', duration=analyst_time,
                            models="|".join(m for m in models[:2]))
            yield f"data: {json.dumps({'event': 'complete', 'status': 'error'})}\n\n"
            return

        # ========== 阶段2：流式调用决策者 ==========
        yield f"data: {json.dumps({'event': 'decision_start'})}\n\n"

        start_time = time.time()

        # 构造 AnalystOpinion 对象供决策者提示词使用
        from types import SimpleNamespace
        opinion_objects = [
            SimpleNamespace(
                analyst_name='分析师A',
                temperature=temp_a,
                opinion=analyst_opinions[0]
            ),
            SimpleNamespace(
                analyst_name='分析师B',
                temperature=temp_b,
                opinion=analyst_opinions[1]
            )
        ]
        decision_system = get_decision_maker_system_prompt(market)
        decision_prompt = get_decision_maker_user_prompt(opinion_objects, market)

        decision_full = ""
        chunk_queue = asyncio.Queue()  # 新队列，避免残留

        async def run_decision_stream():
            """流式调用决策者，将 chunk 放入队列"""
            try:
                response = await ai_analyzer.async_client.chat.completions.create(
                    model=ai_analyzer.config['decision_maker']['model'],
                    messages=[
                        {"role": "system", "content": decision_system},
                        {"role": "user", "content": decision_prompt}
                    ],
                    temperature=temp_d,
                    max_tokens=ai_analyzer.config['decision_maker']['max_tokens'],
                    stream=True,
                )
                async for chunk in response:
                    if chunk.choices and chunk.choices[0].delta.content:
                        content = chunk.choices[0].delta.content
                        await chunk_queue.put(('decision_chunk', None, content))
                await chunk_queue.put(('decision_done', None, None))
            except asyncio.CancelledError:
                raise  # 重新抛出，确保 asyncio 正确清理
            except Exception as e:
                await chunk_queue.put(('decision_error', None, str(e)))

        task_d = asyncio.create_task(run_decision_stream())
        tasks.append(task_d)

        while True:
            msg_type, _, content = await chunk_queue.get()
            if msg_type == 'decision_chunk':
                decision_full += content
                yield f"data: {json.dumps({'event': 'decision_chunk', 'content': content})}\n\n"
            elif msg_type == 'decision_done':
                break
            elif msg_type == 'decision_error':
                yield f"data: {json.dumps({'event': 'error', 'message': content})}\n\n"
                break

        decision_time = time.time() - start_time

        timing = {
            'analysts': analyst_time,
            'decision_maker': decision_time,
            'total': analyst_time + decision_time
        }

        # 解析完全分类(供前端画价位线;解析失败为 None,前端自动降级纯文本)
        from ChanAnalyzer.prompts.decision_maker import parse_classification
        classification = parse_classification(decision_full)

        yield f"data: {json.dumps({'event': 'decision_done', 'decision': decision_full, 'timing': timing,
                                   'classification': classification}, ensure_ascii=False)}\n\n"
        # 落库(回溯复盘):三位输出全文+模型+耗时;失败不影响返回
        _save_ai_record(
            user_id, market, code, resolved_name, kl_period, status='completed',
            a_text=analyst_opinions[0], b_text=analyst_opinions[1], d_text=decision_full,
            models="|".join([models[0] if models else "", models[1] if len(models) > 1 else "",
                             ai_analyzer.config['decision_maker']['model']]),
            duration=timing['total'],
        )
        yield f"data: {json.dumps({'event': 'complete', 'status': 'done'})}\n\n"

    except Exception as e:
        import traceback
        traceback.print_exc()
        yield f"data: {json.dumps({'event': 'error', 'message': str(e)})}\n\n"
        yield f"data: {json.dumps({'event': 'complete', 'status': 'error'})}\n\n"

    finally:
        # 取消所有后台任务，防止客户端断开后 API 继续跑
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=2.0
                )
            except asyncio.TimeoutError:
                pass


@app.post("/api/stock/analyze")
async def analyze_stock(request: AnalyzeRequest, user_id: int = Depends(get_current_user)):
    """
    个股分析接口 (SSE 流式输出)

    请求体:
    {
        "code": "000001",
        "temperatures": {
            "analyst_a": 0.3,
            "analyst_b": 0.6,
            "decision_maker": 0.3
        }
    }

    普通用户每日 AI_DAILY_LIMIT 次（进入即预扣，双分析师全失败自动返还），admin 不限量。
    """
    # 审核校验 + 每日次数预扣（任一失败直接 403 JSON，SSE 不会建立）
    charged = False
    with get_db() as db:
        assert_approved(db, user_id)
        user = get_user_by_id(db, user_id)
        if user and user.role != 'admin':
            if not consume_ai_usage(db, user_id):
                raise HTTPException(
                    status_code=403,
                    detail=f"今日 {AI_DAILY_LIMIT} 次 AI 分析已用完，明日自动重置",
                )
            charged = True

    return StreamingResponse(
        stream_analyze_stock(
            code=request.code,
            temperatures=request.temperatures,
            user_id=user_id,
            charged=charged,
            period=request.period,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",        # 禁止代理/浏览器缓存事件流
            "X-Accel-Buffering": "no",          # 禁止 nginx 反代缓冲（否则 SSE 会一次性吐出）
        },
    )


@app.get("/api/ai/records")
async def list_ai_records(code: str = "", market: str = "", page: int = 1,
                          limit: int = 10, user_id: int = Depends(get_current_user)):
    """当前用户的历史 AI 分析记录(可选按标的/市场过滤,时间倒序分页)"""
    from ChanAnalyzer.database import AIAnalysisRecord
    limit = max(1, min(limit, 50))
    page = max(1, page)
    with get_db() as db:
        q = db.query(AIAnalysisRecord).filter(AIAnalysisRecord.user_id == user_id)
        if code:
            q = q.filter(AIAnalysisRecord.code == code.strip().upper()
                         if market == "binance" else code.strip())
        if market:
            q = q.filter(AIAnalysisRecord.market == market)
        total = q.count()
        rows = (q.order_by(AIAnalysisRecord.created_at.desc())
                .offset((page - 1) * limit).limit(limit).all())
        return {"total": total, "page": page, "records": [r.to_dict() for r in rows]}


@app.delete("/api/ai/records/{record_id}")
async def delete_ai_record(record_id: int, user_id: int = Depends(get_current_user)):
    """删除自己的一条分析记录(admin 可删任意)"""
    from ChanAnalyzer.database import AIAnalysisRecord
    with get_db() as db:
        rec = db.query(AIAnalysisRecord).filter(AIAnalysisRecord.id == record_id).first()
        if rec is None:
            raise HTTPException(status_code=404, detail="记录不存在")
        user = get_user_by_id(db, user_id)
        if rec.user_id != user_id and (user is None or user.role != "admin"):
            raise HTTPException(status_code=403, detail="只能删除自己的记录")
        db.delete(rec)
        db.commit()
    return {"ok": True}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.getenv("PORT", "8899")))
