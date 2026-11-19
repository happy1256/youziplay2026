"""Optional safety detection. Importing this module never imports an ML runtime."""
__version__='1.0.0'

class UnavailableSafety:
    def __init__(self,message):self.message=message
    def close(self):pass
    def status(self):return {'stage':'disabled','message':self.message}

def attach_safety(app,config_path=None):
    """Failure isolation also covers installation/configuration failures."""
    try:
        from .bridge import attach_safety as attach
        return attach(app,config_path)
    except Exception as exc:
        import logging
        logging.getLogger('guard.safety').exception('Optional safety module could not load')
        return UnavailableSafety(str(exc))
