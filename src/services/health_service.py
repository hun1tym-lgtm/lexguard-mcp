"""
Health Service - 헬스 체크 비즈니스 로직
"""
import os
import asyncio
from .research_service import ResearchService
from ..repositories.base import LAW_API_SEARCH_URL


class HealthService:
    """헬스 체크 관련 비즈니스 로직을 처리하는 Service"""
    
    @staticmethod
    async def check_health(probe_api=False) -> dict:
        """헬스 체크 - 환경 변수 및 API 키 상태 확인"""
        api_key = os.environ.get("LAW_API_KEY", "")
        
        has_api_key = bool(api_key)
        api_key_length = len(api_key) if api_key else 0

        
        env_file_exists = os.path.exists(".env")
        
        env_vars_status = {
            "LAW_API_KEY": {
                "exists": "LAW_API_KEY" in os.environ,
                "has_value": has_api_key,
                "length": api_key_length,
                "preview": None
            },
            "LOG_LEVEL": {
                "exists": "LOG_LEVEL" in os.environ,
                "value": os.environ.get("LOG_LEVEL", "INFO (default)")
            },
            "PORT": {
                "exists": "PORT" in os.environ,
                "value": os.environ.get("PORT", "8099 (default)")
            }
        }
        
        # API 준비 상태 확인
        api_ready = has_api_key  # API 키가 있으면 준비됨
        
        # Health Check는 항상 HTTP 200을 반환해야 함 (Render가 스핀다운 방지)
        # status가 "ok"가 아니어도 200을 반환하여 서버가 살아있음을 알림
        connection = "not_checked"
        if probe_api:
            try:
                data = await asyncio.to_thread(ResearchService().fetch, LAW_API_SEARCH_URL, {"target":"law","type":"JSON","query":"소방기본법","display":1,"page":1})
                connection = "connected" if isinstance(data.get("LawSearch"),dict) and "error" not in data else "failed"
            except Exception:
                connection = "failed"
        return {
            "status": "ok" if api_ready else "warning",
            "environment": {
                "law_api_key": {
                    "configured": has_api_key,
                    "length": api_key_length,
                    "preview": None,
                    "source": "환경 변수" if has_api_key else "설정되지 않음 (선택사항)",
                    "usage": "국가법령정보센터 API의 OC 파라미터로 사용됩니다."
                },
                "env_file": {
                    "exists": env_file_exists,
                    "path": ".env",
                    "loaded": env_file_exists
                },
                "env_vars": env_vars_status,
                "api_ready": api_ready,
                "api_status": "ready" if api_ready else "not_ready",
                "api_status_message": "API 키가 설정되어 있습니다. 실제 API 연결은 별도 검색으로 확인해야 합니다." if api_ready else "API 키가 설정되지 않아 일부 검색 기능이 제한될 수 있습니다."
            },
            "message": "한국 법령 MCP 서버가 정상적으로 실행 중입니다." if api_ready else "서버는 실행 중이지만 API 키가 설정되지 않았습니다.",
            "note": "LAW_API_KEY가 설정되어 있으면 모든 API 요청의 OC 파라미터에 자동으로 포함됩니다." if api_ready else "LAW_API_KEY를 설정하면 더 많은 검색 기능을 사용할 수 있습니다.",
            "api_connection": connection,
            "server": "active"  # Render Health Check를 위한 명시적 상태 표시
        }

